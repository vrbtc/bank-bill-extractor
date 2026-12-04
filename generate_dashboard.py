#!/usr/bin/env python
# -*- coding: utf-8 -*-
import json
import os
import sys
import traceback
from datetime import datetime, timezone, timedelta

# 北京时区（UTC+8），用于 generated_at 显示，避免 GitHub Actions runner 的 UTC 误读
BJ_TZ = timezone(timedelta(hours=8))

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from this_month_bills import (
    BillExtractor, get_upcoming_bills, get_overdue_bills,
    collect_quality_alerts,
)


def _log_quality_alerts(alerts):
    """提取质量告警写日志（P0-1：失败不再静默，ERROR 级别）。"""
    for f in alerts.get('extraction_failures', []):
        label = f" ({f['label']})" if f.get('label') else ''
        print(f"ERROR: 待人工提取 - {f['bank']}{label} 「{f['subject']}」 "
              f"邮件 {f['date']} 还款日 {f['due_dates']} - {f['reason']}")
    for s in alerts.get('suspicious', []):
        label = f" ({s['label']})" if s.get('label') else ''
        print(f"WARN: 疑似误提取 - {s['bank']}{label} 金额 {s['amounts']} - {s['reason']}")
    for n in alerts.get('needs_review', []):
        label = f" ({n['label']})" if n.get('label') else ''
        print(f"WARN: 还款日缺失待确认 - {n['bank']}{label} 金额 {n['amounts']} - {n['reason']}")
    for e in alerts.get('email_failures', []):
        print(f"ERROR: 邮箱拉取失败 - {e['email']} ({e.get('label', '')}) - {e['error']}")
    for u in alerts.get('unrecognized_subjects', []):
        print(f"WARN: 非已知账单主题（未入链）- {u.get('subject', '')} ({u.get('date', '')})")
    # 附件型历史账单回执（已抑制告警，不推飞书）：仅日志可见，便于追溯
    for a in alerts.get('attachment_bills', []):
        label = f" ({a['label']})" if a.get('label') else ''
        print(f"INFO: 附件型历史账单回执（已抑制告警，不推飞书）- {a['bank']}{label} "
              f"「{a['subject']}」 邮件 {a['date']} - {a['reason']}")
        try:
            from run_logger import log_event
            log_event("attachment_bill_suppressed", bank=a['bank'],
                      label=a.get('label', ''), subject=a['subject'],
                      date=a.get('date', ''), reason=a['reason'],
                      attachments=a.get('attachments', []))
        except Exception:
            pass


def _load_sms_cards_for_dashboard():
    """读取本地 card_state.json + cards.yaml，整理出仪表盘可用额度区块数据。

    返回 dict：{updated_at, cards: [{bank,last4,available_limit,total_limit,
    statement_balance,min_due,due_date,event_ts,confidence}], loans: [...]}；
    文件不存在返回 None。total_limit 来自 cards.yaml（用户登记，非权威字段）。
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'card_state.json')
    if not os.path.exists(path):
        return None
    try:
        doc = json.load(open(path, 'r', encoding='utf-8'))
    except Exception as e:
        print(f'WARN: card_state.json 读取失败: {e}')
        return None

    # cards.yaml 总额度映射（bank|last4 → total_limit）
    total_by_key = {}
    yaml_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cards.yaml')
    if os.path.exists(yaml_path):
        try:
            import yaml
            ydoc = yaml.safe_load(open(yaml_path, 'r', encoding='utf-8')) or {}
            for c in ydoc.get('cards', []):
                total_by_key[f"{c.get('bank', '')}|{str(c.get('last4') or '')}"] = c.get('total_limit')
        except Exception as e:
            print(f'WARN: cards.yaml 读取失败: {e}')

    cards, loans = [], []
    for key, st in (doc.get('cards') or {}).items():
        cards.append({
            'key': key,
            'bank': st.get('bank') or key.split('|')[0],
            'last4': st.get('last4') or '',
            'available_limit': st.get('available_limit'),
            'total_limit': total_by_key.get(key),
            'statement_balance': st.get('statement_balance'),
            'min_due': st.get('min_due'),
            'due_date': st.get('due_date'),
            'event_ts': st.get('event_ts'),
            'confidence': st.get('confidence'),
            'source': st.get('source'),
        })
    for key, st in (doc.get('loans') or {}).items():
        rep = st.get('last_repayment') or {}
        parts = key.split('|')
        loans.append({
            'key': key,
            'bank': st.get('bank') or (parts[1] if len(parts) > 1 else key),
            'note': rep.get('loan_note', ''),
            'amount': rep.get('amount'),
            'event_ts': rep.get('event_ts'),
        })
    return {'updated_at': doc.get('updated_at'), 'cards': cards, 'loans': loans}


def _push_quality_alerts(alerts):
    """cloud 角色：经飞书推送「待人工提取」告警卡片。失败不影响仪表盘生成。"""
    if not (alerts.get('extraction_failures') or alerts.get('suspicious')
            or alerts.get('needs_review') or alerts.get('email_failures')):
        return
    try:
        from feishu_notify import FeishuNotifier
        notifier = FeishuNotifier()
        result = notifier.send_extraction_alerts(
            failures=alerts.get('extraction_failures'),
            suspicious=alerts.get('suspicious'),
            needs_review=alerts.get('needs_review'),
            email_errors=alerts.get('email_failures'),
        )
        if isinstance(result, dict) and result.get('skipped'):
            print(f"Extraction alert card skipped: {result.get('reason', 'skipped')}")
        else:
            print("Extraction alert card pushed to Feishu")
    except Exception as e:
        print(f'Extraction alert push warning: {e}')


def generate_dashboard():
    output_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'gh-pages')
    os.makedirs(output_dir, exist_ok=True)

    # 运行角色（P0-7 云端优先）：local 只提取+刷仪表盘，不写滴答不推飞书
    from config import get_run_role
    role = get_run_role()
    print(f'Run role: {role}')

    print('Connecting to email and extracting bills...')
    extractor = BillExtractor()
    try:
        bills = extractor.fetch_and_extract(limit=100)
        print(f'Extracted {len(bills)} bill emails')
        extract_error = None
    except Exception as e:
        print(f'Extraction error: {e}')
        traceback.print_exc()
        bills = []
        extract_error = str(e)

    # 提取质量告警（P0-1/P0-2/P0-3/P0-4）
    from this_month_bills import collect_quality_alerts
    alerts = collect_quality_alerts(
        bills,
        email_failures=getattr(extractor, 'email_failures', []),
        unrecognized=getattr(extractor, 'unrecognized_subjects', []),
    )
    _log_quality_alerts(alerts)

    # Sync to TickTick (optional, won't fail the build if errors occur)
    # 仅 cloud 角色执行：local 不写滴答，避免双实例双写重建已还任务
    if bills and not extract_error and role == 'cloud':
        try:
            sync_to_ticktick(bills)
        except Exception as e:
            print(f'TickTick sync warning: {e}')
    elif role != 'cloud':
        print('TickTick sync skipped (local role, cloud-first)')

    # Push today's all TickTick tasks to Feishu group (optional, won't fail the build if errors occur)
    # 注意：现在推送的是今日所有代办（从 TickTick 拉取），不再依赖账单数据
    # 仅 cloud 角色推送；告警卡片同样只由云端推送
    if role == 'cloud':
        try:
            push_to_feishu()
        except Exception as e:
            print(f'Feishu push warning: {e}')
        try:
            push_to_wxpusher()
        except Exception as e:
            print(f'WXpusher push warning: {e}')
        _push_quality_alerts(alerts)
    else:
        print('Feishu push skipped (local role, cloud-first); alerts logged only')

    now = datetime.now(BJ_TZ)  # 北京时间，避免 runner UTC
    all_upcoming = get_upcoming_bills(bills, days=None)
    upcoming_15 = get_upcoming_bills(bills, days=15)
    upcoming_7 = get_upcoming_bills(bills, days=7)
    upcoming_3 = get_upcoming_bills(bills, days=3)

    # 过滤已在滴答清单完成的银行：
    # 调用 TickTick API 拉取"信用卡还款"项目所有未完成任务标题，
    # 凡是 bills 里有但 TickTick 里没有对应任务的银行 = 用户已完成 → 从仪表盘移除
    # 云端 runner 没有 completed_titles.json，这是唯一能让云端感知完成状态的方式
    active_titles = set()
    try:
        active_titles = _get_active_ticktick_titles()
        if active_titles:
            completed = set()
            completed |= _filter_completed_banks(all_upcoming, active_titles)
            _filter_completed_banks(upcoming_15, active_titles)
            _filter_completed_banks(upcoming_7, active_titles)
            _filter_completed_banks(upcoming_3, active_titles)
            if completed:
                print(f"Filtered {len(completed)} completed banks from dashboard: {completed}")
    except Exception as e:
        print(f"TickTick completed-filter warning: {e}")

    # 超过宽限期未确认账单（P0-6）：此前被 -3 天宽限从所有报表隐藏，
    # 导致「是否已还」无任何账单级状态可答。滴答侧本就保留逾期任务直到
    # 勾选，这里与活跃任务交叉后展示「仍开着未确认」的账单。
    # 注意：完成过滤只在 cloud 角色生效——cloud 已先执行 sync_to_ticktick，
    # 任务存在性才有「未确认」语义；local 未同步，不过滤，展示全部逾期组。
    overdue_unconfirmed = []
    try:
        overdue_all = get_overdue_bills(bills, grace_days=3)
        if active_titles and role == 'cloud':
            _filter_completed_banks(overdue_all, active_titles)
        for bank_key, info in sorted(
            overdue_all.items(),
            key=lambda x: x[1]['earliest_due_date']['days_until'] if x[1]['earliest_due_date'] else 999
        ):
            if info['total_amount'] > 0 and info['earliest_due_date']:
                days = info['earliest_due_date']['days_until']
                bank_name = info.get('bank_name', bank_key.split('|')[0] if '|' in bank_key else bank_key)
                source_label = info.get('source_label', '')
                sub_account = info.get('sub_account', '')
                base_name = f"{bank_name}({sub_account})" if sub_account else bank_name
                display_name = f"{base_name} ({source_label})" if source_label else base_name
                overdue_unconfirmed.append({
                    'bank': display_name,
                    'amount': info['total_amount'],
                    'due_date': info['earliest_due_date']['date'],
                    'days_until': days,
                    'overdue_days': -days,
                })
        if overdue_unconfirmed:
            print(f"Overdue unconfirmed (beyond grace): {len(overdue_unconfirmed)} groups")
    except Exception as e:
        print(f"Overdue-unconfirmed warning: {e}")

    total_all = sum(info['total_amount'] for info in all_upcoming.values() if info['total_amount'] > 0)
    total_15 = sum(info['total_amount'] for info in upcoming_15.values() if info['total_amount'] > 0)
    total_7 = sum(info['total_amount'] for info in upcoming_7.values() if info['total_amount'] > 0)
    total_3 = sum(info['total_amount'] for info in upcoming_3.values() if info['total_amount'] > 0)

    banks_count_15 = len([b for b, i in upcoming_15.items() if i['total_amount'] > 0])
    banks_count_7 = len([b for b, i in upcoming_7.items() if i['total_amount'] > 0])
    banks_count_all = len([b for b, i in all_upcoming.items() if i['total_amount'] > 0])

    urgent_bills = []
    for bank_key, info in sorted(upcoming_15.items(), key=lambda x: x[1]['earliest_due_date']['days_until'] if x[1]['earliest_due_date'] else 999):
        if info['total_amount'] > 0 and info['earliest_due_date']:
            days = info['earliest_due_date']['days_until']
            bank_name = info.get('bank_name', bank_key.split('|')[0] if '|' in bank_key else bank_key)
            source_label = info.get('source_label', '')
            sub_account = info.get('sub_account', '')
            # 子账户标识（如招行车贷）拼在银行名后；YY 后缀：QQ 邮箱的账单追加 (YY) 标识
            base_name = f"{bank_name}({sub_account})" if sub_account else bank_name
            display_name = f"{base_name} ({source_label})" if source_label else base_name
            urgent_bills.append({
                'bank': display_name,
                'amount': info['total_amount'],
                'due_date': info['earliest_due_date']['date'],
                'days_until': days,
                'status': 'urgent' if days <= 1 else ('warning' if days <= 3 else ('attention' if days <= 7 else 'normal'))
            })

    # 从原始 bills 汇总：额度 / 账单日 / label（按 bank|label 取最新）
    extra_by_key = {}
    for bill in bills:
        bank_name = bill.get('bank_name') or ''
        label = bill.get('source_label') or ''
        key = f"{bank_name}|{label}"
        prev = extra_by_key.get(key) or {}
        entry = {
            'bank_name': bank_name,
            'source_label': label,
            'credit_limit': bill.get('credit_limit') or prev.get('credit_limit'),
            'statement_date': None,
            'statement_day': bill.get('statement_day') or prev.get('statement_day'),
            'last4': bill.get('last4') or prev.get('last4'),
        }
        sdates = bill.get('statement_dates') or []
        if sdates:
            entry['statement_date'] = sdates[0]
        elif prev.get('statement_date'):
            entry['statement_date'] = prev['statement_date']
        # 保留更大额度（同卡多次账单）
        if prev.get('credit_limit') and entry.get('credit_limit'):
            entry['credit_limit'] = max(float(prev['credit_limit']), float(entry['credit_limit']))
        elif prev.get('credit_limit') and not entry.get('credit_limit'):
            entry['credit_limit'] = prev['credit_limit']
        extra_by_key[key] = entry

    all_bills_data = []
    for bank_key, info in sorted(all_upcoming.items(), key=lambda x: x[1]['earliest_due_date']['days_until'] if x[1]['earliest_due_date'] else 999):
        if info['total_amount'] > 0 and info['earliest_due_date']:
            bank_name = info.get('bank_name', bank_key.split('|')[0] if '|' in bank_key else bank_key)
            source_label = info.get('source_label', '')
            sub_account = info.get('sub_account', '')
            base_name = f"{bank_name}({sub_account})" if sub_account else bank_name
            display_name = f"{base_name} ({source_label})" if source_label else base_name
            extra = extra_by_key.get(bank_key) or extra_by_key.get(f"{bank_name}|{source_label}") or {}
            due = info['earliest_due_date']['date']
            due_day = None
            try:
                due_day = int(str(due).replace('/', '-')[8:10])
            except Exception:
                pass
            stmt_date = extra.get('statement_date')
            stmt_day = extra.get('statement_day')
            if not stmt_day and stmt_date:
                try:
                    stmt_day = int(str(stmt_date)[8:10])
                except Exception:
                    pass
            all_bills_data.append({
                'bank': display_name,
                'bank_name': bank_name,
                'source_label': source_label,
                'amount': info['total_amount'],
                'due_date': due,
                'due_day': due_day,
                'statement_date': stmt_date,
                'statement_day': stmt_day,
                'credit_limit': extra.get('credit_limit'),
                'days_until': info['earliest_due_date']['days_until'],
                'status': 'urgent' if info['earliest_due_date']['days_until'] <= 1 else ('warning' if info['earliest_due_date']['days_until'] <= 3 else ('attention' if info['earliest_due_date']['days_until'] <= 7 else 'normal'))
            })

    data = {
        'generated_at': now.strftime('%Y-%m-%d %H:%M:%S'),
        'total_all': total_all,
        'total_15': total_15,
        'total_7': total_7,
        'total_3': total_3,
        'banks_count_15': banks_count_15,
        'banks_count_7': banks_count_7,
        'banks_count_all': banks_count_all,
        'bills_count': len(bills),
        'urgent_bills': urgent_bills,
        'all_bills': all_bills_data,
        'overdue_unconfirmed': overdue_unconfirmed,
        'extract_error': extract_error,
        'extraction_alerts': {
            'extraction_failures': len(alerts.get('extraction_failures', [])),
            'suspicious': len(alerts.get('suspicious', [])),
            'needs_review': len(alerts.get('needs_review', [])),
            'email_failures': len(alerts.get('email_failures', [])),
            # 附件型历史账单回执（已抑制，不参与飞书告警）：仅统计可见
            'attachment_bills': len(alerts.get('attachment_bills', [])),
        },
    }

    # 短信链路可用额度（2026-11-25）：读本地 card_state.json（已 gitignore，
    # 云端 runner 无此文件 → 区块自动隐藏）。只做展示，不改账单/现金流字段。
    data['sms_cards'] = _load_sms_cards_for_dashboard()

    data_json = json.dumps(data, ensure_ascii=False)
    html = build_html(data_json)

    with open(os.path.join(output_dir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(html)

    with open(os.path.join(output_dir, 'data.json'), 'w', encoding='utf-8') as f:
        f.write(data_json)

    print(f"Dashboard generated at {output_dir}")
    print(f"Total upcoming (all): {total_all:,.2f}")
    print(f"Total upcoming (15 days): {total_15:,.2f}")

    # 运行日志留存（本地由 auto-sync 推送 GitHub；云端由 deploy.yml 推回 main）
    try:
        from run_logger import log_event
        log_event("dashboard", runner="generate_dashboard",
                  bills=len(bills), total_all=total_all,
                  total_15=total_15, banks_all=banks_count_all)
    except Exception:
        pass
    return True


def _get_active_ticktick_titles():
    """从 TickTick 拉取"信用卡还款"项目所有未完成任务标题集合。

    用于感知用户已完成的银行：凡是在 bills 里有但 TickTick 里
    没有对应任务的银行 = 用户已完成（或删除）→ 仪表盘不显示。

    云端 runner 没有 completed_titles.json 本地文件，这是唯一能让云端
    感知完成状态的方式。
    """
    api_key = os.environ.get('TICKTICK_API_KEY', '').strip()
    if not api_key:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
        if os.path.exists(config_path):
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    api_key = json.load(f).get('ticktick_api_key', '').strip()
            except Exception:
                pass
    if not api_key:
        return set()

    from ticktick_api import TickTickAPI
    api = TickTickAPI(api_key=api_key)
    project_id = api.find_or_create_project("信用卡还款")
    tasks = api.get_project_tasks(project_id)
    return {t.get("title", "") for t in tasks}


def _filter_completed_banks(upcoming_dict, active_titles):
    """从 upcoming_dict 里删除已在 TickTick 完成的银行（原地修改）。

    匹配规则：用银行全称+总额+YY后缀构造任务标题
    `💳 {abbr} {total:.2f} 元` 或 `💳 {abbr} {total:.2f} 元 (YY)`，
    如果该标题不在 active_titles 里，视为用户已完成。

    多邮箱模式：upcoming_dict 的 key 是 bank_name|source_label，
    info 里有 bank_name 和 source_label 字段。

    Returns:
        set[str]: 被移除的银行 key 集合
    """
    from ticktick_sync import TickTickSync
    to_remove = []
    for bank_key, info in upcoming_dict.items():
        total = info.get('total_amount', 0)
        if total <= 0:
            continue
        bank_name = info.get('bank_name', bank_key.split('|')[0] if '|' in bank_key else bank_key)
        source_label = info.get('source_label', '')
        sub_account = info.get('sub_account', '')
        # 与 ticktick_sync._build_task 的标题构造保持一致（含子账户如"招行车贷"）
        title = TickTickSync._task_title(bank_name, total, source_label=source_label, sub_account=sub_account)
        if title not in active_titles:
            to_remove.append(bank_key)
    for bank_key in to_remove:
        del upcoming_dict[bank_key]
    return set(to_remove)


def sync_to_ticktick(bills):
    """Sync bills to TickTick. Optional - skips if API key not configured."""
    try:
        from ticktick_sync import TickTickSync
    except Exception as e:
        print(f'TickTick sync: import failed ({e}), skipping')
        return

    # Check if API key is configured
    api_key = os.environ.get('TICKTICK_API_KEY', '')
    if not api_key:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
        if os.path.exists(config_path):
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    config = json.load(f)
                    api_key = config.get('ticktick_api_key', '')
            except Exception:
                pass

    if not api_key:
        print('TickTick sync: TICKTICK_API_KEY not configured, skipping')
        return

    print('\n--- TickTick Sync ---')
    sync = TickTickSync(api_key=api_key)

    # 云端为主架构：全量同步（含逾期账单），与本地 daily_run.py 一致。
    # 已还款账单由 ticktick_completed_amounts.json 精确剔除（银行+邮箱+子账户+金额+还款日），
    # 该状态文件已随 repo 持久化，云端每次运行后 commit 回 main，形成状态闭环。
    bills_data = {
        'generated_at': datetime.now(BJ_TZ).strftime('%Y-%m-%d %H:%M:%S'),
        'bills': bills
    }

    # Clean up old tasks first
    try:
        cleanup = sync.cleanup_old_tasks()
        print(f"  Cleaned up {cleanup['deleted']} expired tasks, {cleanup['remaining']} remaining")
    except Exception as e:
        print(f"  Cleanup warning: {e}")

    # Sync new bills
    result = sync.sync_bills(bills_data)
    if result.get('success'):
        print(f"  Created: {result['total_created']} tasks")
        print(f"  Skipped: {result['total_skipped']} (already exist)")
        print(f"  Updated: {result.get('total_updated', 0)} (reminder time fix)")
        if result.get('errors'):
            print(f"  Errors: {result['errors']}")
        for c in result.get('created', []):
            if 'error' not in c:
                print(f"    + {c['title']}")
            else:
                print(f"    ! {c['bank']}: {c['error']}")
        for u in result.get('updated', []):
            print(f"    ↻ {u['title']} (reminder updated)")
    else:
        print(f"  Sync info: {result.get('message', 'unknown')}")
    print('--- TickTick Sync Done ---\n')


def push_to_feishu(dry_run=False, slot_id=None):
    """Push today's all TickTick tasks to Feishu group.

    推送档位制（2026-10-24）：由 push_schedule.PUSH_SLOTS 按北京时间判定档位
    （morning/afternoon/t1700/evening/t2200），同档位每天只推一次；
    无未完成待办时 send_today_tasks 返回 skipped，不推送。

    Args:
        dry_run: True 只构建不发送
        slot_id: 指定档位（本地兜底 local_fallback.py 用，跳过窗口判断）；
                 缺省按当前北京时间窗口判定
    """
    try:
        from feishu_notify import FeishuNotifier
    except Exception as e:
        print(f'Feishu push: import failed ({e}), skipping')
        return

    webhook_url = os.environ.get('FEISHU_WEBHOOK_URL', '').strip()
    if not webhook_url:
        print('Feishu push: FEISHU_WEBHOOK_URL not configured, skipping')
        return

    # 需要 TICKTICK_API_KEY 来拉取今日代办
    api_key = os.environ.get('TICKTICK_API_KEY', '').strip()
    if not api_key:
        config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
        if os.path.exists(config_path):
            try:
                with open(config_path, 'r', encoding='utf-8') as f:
                    api_key = json.load(f).get('ticktick_api_key', '').strip()
            except Exception:
                pass

    if not api_key:
        print('Feishu push: TICKTICK_API_KEY not configured, cannot fetch today tasks, skipping')
        return

    print('\n--- Feishu Push (代办提醒) ---')

    # 推送档位制（2026-10-24）：替代原 09:00-22:30 硬守卫 + hour<14 模式分支。
    # cron 延迟 3-5.5h 无法精确命中时刻，改为按北京时间档位判定；同档位每天只推一次。
    # slot_id 由本地兜底看门狗显式指定时，跳过窗口判断直接推该档位。
    from push_schedule import current_slot, already_pushed_today, mark_pushed_today, PUSH_SLOTS
    if slot_id:
        slot = next((s for s in PUSH_SLOTS if s["id"] == slot_id), None)
    else:
        slot = current_slot()
    if not slot:
        now_bj = datetime.now(BJ_TZ)
        print(f"  跳过推送：北京时间 {now_bj.strftime('%H:%M')} 不在任何推送档位")
        print('--- Feishu Push Done ---\n')
        return
    if already_pushed_today('feishu', slot['id']):
        print(f"  跳过推送：今日 {slot['id']} 档（{slot['label']}）已推送过（防重复）")
        print('--- Feishu Push Done ---\n')
        return
    now_bj = datetime.now(BJ_TZ)
    print(f"  档位：{slot['id']}（{slot['label']}，北京 {now_bj.strftime('%H:%M')}）")

    notifier = FeishuNotifier(webhook_url=webhook_url)
    result = notifier.send_today_tasks(api_key=api_key, days=slot['days'], dry_run=dry_run)
    if isinstance(result, dict) and result.get('skipped'):
        # 无未完成待办：不推送（2026-10-24 用户要求）
        print(f"  无待办事项，不推送（{result.get('reason', 'no_tasks')}）")
        print('--- Feishu Push Done ---\n')
        return
    print(f"  Push result: {result.get('StatusMessage', result)}")
    if not dry_run:
        mark_pushed_today('feishu', slot['id'])
    print('--- Feishu Push Done ---\n')


def wxpusher_enabled_flag():
    """WXpusher 总开关：config.json 的 wxpusher_enabled 或环境变量 WXPUSHER_ENABLED=1。

    提取为独立函数便于测试打桩（config 为 true 后，测试用 patch 模拟关闭态，
    不再与本地真实配置耦合）。
    """
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.json')
    if os.path.exists(config_path):
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                if bool(json.load(f).get('wxpusher_enabled', False)):
                    return True
        except Exception:
            pass
    return os.environ.get('WXPUSHER_ENABLED', '').strip().lower() in ('1', 'true', 'yes')


def push_to_wxpusher(dry_run=False, force=False, slot_id=None):
    """Push today's all TickTick tasks to WeChat via WXpusher.

    档位制（2026-10-24）：仅在 t1700 / t2200 两个档位推送（用户要求：
    仅下午 17:00 与晚上 22:00）；同档位每天只推一次；
    无未完成待办时不推送。

    Args:
        dry_run: True 只构建不发送
        force: True 无视 wxpusher_enabled 开关（本地测试用）
        slot_id: 指定档位（本地兜底 local_fallback.py 用，跳过窗口判断）

    开关：config.json 的 wxpusher_enabled（默认 false，未配置时跳过）；
    环境变量 WXPUSHER_ENABLED=1 可临时开启。
    """
    try:
        from wxpusher_notify import WXPusherNotifier
    except Exception as e:
        print(f'WXpusher push: import failed ({e}), skipping')
        return

    # 开关检查（与飞书 webhook 的 env/config 双路一致）
    if not force and not wxpusher_enabled_flag():
        print('WXpusher push skipped (wxpusher_enabled not set)')
        return

    print('\n--- WXpusher Push (微信提醒) ---')

    # 档位制（2026-10-24）：仅 t1700/t2200 两个档位推送；同档位每天只推一次
    # slot_id 由本地兜底看门狗显式指定时，跳过窗口判断直接推该档位。
    from push_schedule import current_slot, already_pushed_today, mark_pushed_today, PUSH_SLOTS, WXPUSHER_SLOTS
    if slot_id:
        slot = next((s for s in PUSH_SLOTS if s["id"] == slot_id), None)
    else:
        slot = current_slot()
    if not slot or slot['id'] not in WXPUSHER_SLOTS:
        now_bj = datetime.now(BJ_TZ)
        print(f"  跳过推送：北京时间 {now_bj.strftime('%H:%M')} 不在推送档位（仅 17:00/22:00 档）")
        print('--- WXpusher Push Done ---\n')
        return
    if already_pushed_today('wxpusher', slot['id']):
        print(f"  跳过推送：今日 {slot['id']} 档已推送过（防重复）")
        print('--- WXpusher Push Done ---\n')
        return
    now_bj = datetime.now(BJ_TZ)
    print(f"  档位：{slot['id']}（{slot['label']}，北京 {now_bj.strftime('%H:%M')}）")

    notifier = WXPusherNotifier()
    result = notifier.send_today_tasks(days=slot['days'], dry_run=dry_run)
    if isinstance(result, dict) and result.get('skipped'):
        # 无未完成待办：不推送（2026-10-24 用户要求）
        print(f"  无待办事项，不推送（{result.get('reason', 'no_tasks')}）")
        print('--- WXpusher Push Done ---\n')
        return
    print(f"  WXpusher result: {result}")
    if not dry_run:
        mark_pushed_today('wxpusher', slot['id'])
    print('--- WXpusher Push Done ---\n')


def build_html(data_json):
    return '''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>银行账单仪表盘</title>
<style>
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif; background: #0f172a; color: #e2e8f0; min-height: 100vh; }
.container { max-width: 960px; margin: 0 auto; padding: 24px 16px; position: relative; }
.header { text-align: center; margin-bottom: 32px; }
.nav-link { position: absolute; top: 28px; right: 16px; display: inline-flex; align-items: center; gap: 6px; padding: 8px 14px; border-radius: 8px; background: #1e293b; border: 1px solid #334155; color: #60a5fa; text-decoration: none; font-size: 13px; font-weight: 600; transition: all 0.2s; z-index: 10; }
.nav-link:hover { border-color: #60a5fa; background: #334155; }
.header h1 { font-size: 28px; font-weight: 700; background: linear-gradient(135deg, #60a5fa, #a78bfa); -webkit-background-clip: text; -webkit-text-fill-color: transparent; margin-bottom: 8px; }
.header h1 .title-icon { -webkit-text-fill-color: initial; }
.header .subtitle { color: #94a3b8; font-size: 14px; }
.header .update-time { color: #64748b; font-size: 12px; margin-top: 4px; }
.error-banner { background: #7f1d1d; border: 1px solid #dc2626; color: #fca5a5; padding: 12px 16px; border-radius: 8px; margin-bottom: 20px; font-size: 14px; }
.stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 16px; margin-bottom: 32px; }
.stat-card { background: #1e293b; border-radius: 12px; padding: 20px; border: 1px solid #334155; transition: transform 0.2s; }
.stat-card:hover { transform: translateY(-2px); }
.stat-card.urgent { border-color: #dc2626; background: linear-gradient(135deg, #1e293b, #450a0a); }
.stat-card.warning { border-color: #f59e0b; background: linear-gradient(135deg, #1e293b, #451a03); }
.stat-card.attention { border-color: #eab308; }
.stat-card .label { font-size: 13px; color: #94a3b8; margin-bottom: 8px; }
.stat-card .value { font-size: 28px; font-weight: 700; }
.stat-card .value.red { color: #f87171; }
.stat-card .value.orange { color: #fb923c; }
.stat-card .value.yellow { color: #facc15; }
.stat-card .value.blue { color: #60a5fa; }
.stat-card .sub { font-size: 12px; color: #64748b; margin-top: 4px; }
.section-title { font-size: 18px; font-weight: 600; margin-bottom: 16px; display: flex; align-items: center; gap: 8px; }
.section-title .dot { width: 8px; height: 8px; border-radius: 50%; background: #60a5fa; }
.bills-list { display: flex; flex-direction: column; gap: 12px; margin-bottom: 32px; }
.bill-card { background: #1e293b; border-radius: 10px; padding: 16px 20px; border: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; transition: all 0.2s; }
.bill-card:hover { border-color: #475569; }
.bill-card.status-urgent { border-left: 4px solid #dc2626; }
.bill-card.status-warning { border-left: 4px solid #f59e0b; }
.bill-card.status-attention { border-left: 4px solid #eab308; }
.bill-card.status-normal { border-left: 4px solid #22c55e; }
.bill-left { display: flex; align-items: center; gap: 16px; }
.bank-icon { width: 40px; height: 40px; border-radius: 10px; display: flex; align-items: center; justify-content: center; font-size: 18px; font-weight: 700; background: #334155; color: #94a3b8; flex-shrink: 0; }
.bill-info .bank-name { font-size: 16px; font-weight: 600; }
.bill-info .due-date { font-size: 13px; color: #94a3b8; margin-top: 2px; }
.bill-right { text-align: right; }
.bill-amount { font-size: 20px; font-weight: 700; }
.bill-days { font-size: 13px; margin-top: 2px; }
.bill-days.urgent { color: #f87171; }
.bill-days.warning { color: #fb923c; }
.bill-days.attention { color: #facc15; }
.bill-days.normal { color: #4ade80; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 11px; font-weight: 600; margin-left: 8px; }
.badge.urgent { background: #dc2626; color: #fff; }
.badge.warning { background: #f59e0b; color: #000; }
.sms-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 12px; margin-bottom: 32px; }
.sms-card { background: #1e293b; border-radius: 10px; padding: 16px 18px; border: 1px solid #334155; }
.sms-card .sms-bank { font-size: 15px; font-weight: 600; margin-bottom: 8px; }
.sms-card .sms-limit { font-size: 24px; font-weight: 700; color: #4ade80; }
.sms-card .sms-limit.na { color: #64748b; font-size: 15px; font-weight: 500; }
.sms-card .sms-sub { font-size: 12px; color: #94a3b8; margin-top: 6px; }
.sms-card .sms-ts { font-size: 11px; color: #64748b; margin-top: 6px; }
.sms-loans { margin-bottom: 32px; }
.sms-loans .loan-line { background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 10px 16px; margin-bottom: 8px; display: flex; justify-content: space-between; font-size: 13px; color: #cbd5e1; }
.empty-state { text-align: center; padding: 48px 24px; color: #64748b; }
.empty-state .icon { font-size: 48px; margin-bottom: 12px; }
.footer { text-align: center; padding: 24px 0; color: #475569; font-size: 12px; border-top: 1px solid #1e293b; margin-top: 32px; }
@media (max-width: 600px) {
  .stats-grid { grid-template-columns: 1fr 1fr; }
  .stat-card .value { font-size: 22px; }
  .bill-card { flex-direction: column; align-items: flex-start; gap: 8px; }
  .bill-right { text-align: left; }
  .nav-link { position: static; margin-top: 12px; }
}
</style>
</head>
<body>
<div class="container">
  <a class="nav-link" href="https://vrbtc.github.io/credit-card-planner/" title="打开现金流日历">&#x1F4C5; 现金流日历 &rarr;</a>
  <div class="header">
    <h1><span class="title-icon">&#x1F3E6;</span> 银行账单仪表盘</h1>
    <div class="subtitle">定时从邮箱提取（每日 11:00 / 17:00 北京时间），查看待还款账单</div>
    <div class="update-time" id="updateTime"></div>
  </div>
  <div id="errorBanner"></div>
  <div class="stats-grid" id="statsGrid"></div>
  <div class="section-title"><span class="dot" style="background:#22c55e"></span>信用卡可用额度（短信实时）</div>
  <div id="smsSection"></div>
  <div class="section-title"><span class="dot"></span>近期待还款（15天内）</div>
  <div class="bills-list" id="urgentList"></div>
  <div class="section-title"><span class="dot" style="background:#f59e0b"></span>超过宽限期未确认（需人工核实是否已还）</div>
  <div class="bills-list" id="overdueList"></div>
  <div class="section-title"><span class="dot" style="background:#475569"></span>全部待还款账单</div>
  <div class="bills-list" id="allList"></div>
  <div class="footer">银行账单自动提取系统 &middot; 数据仅供参考，请以实际账单为准</div>
</div>
<script>
const DATA = ''' + data_json + ''';

function fmt(n) { return "\u00A5" + n.toLocaleString("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2}); }

function render() {
  document.getElementById("updateTime").textContent = "更新时间：" + DATA.generated_at + "（北京时间）";

  if (DATA.extract_error) {
    document.getElementById("errorBanner").innerHTML = '<div class="error-banner">\u26A0\uFE0F 上次提取出现错误：' + DATA.extract_error + '</div>';
  } else if (DATA.extraction_alerts && DATA.extraction_alerts.extraction_failures > 0) {
    document.getElementById("errorBanner").innerHTML = '<div class="error-banner">\u26A0\uFE0F 有 ' + DATA.extraction_alerts.extraction_failures + ' 封账单邮件金额提取失败，待人工提取（告警已推送到飞书）</div>';
  }

  const stats = [
    { label: "3天内紧急", value: fmt(DATA.total_3), cls: "urgent", vcls: "red", sub: DATA.total_3 > 0 ? "\u26A0\uFE0F 请尽快还款" : "\u2705 无紧急账单" },
    { label: "7天内待还", value: fmt(DATA.total_7), cls: "warning", vcls: "orange", sub: DATA.banks_count_7 + " 家银行" },
    { label: "15天内待还", value: fmt(DATA.total_15), cls: "attention", vcls: "yellow", sub: DATA.banks_count_15 + " 家银行" },
    { label: "全部待还总额", value: fmt(DATA.total_all), cls: "", vcls: "blue", sub: DATA.banks_count_all + " 家银行，" + DATA.bills_count + "封账单" }
  ];

  document.getElementById("statsGrid").innerHTML = stats.map(function(s) {
    return '<div class="stat-card ' + s.cls + '"><div class="label">' + s.label + '</div><div class="value ' + s.vcls + '">' + s.value + '</div><div class="sub">' + s.sub + '</div></div>';
  }).join("");

  function billCard(b) {
    var icon = b.bank.charAt(0);
    var badge = b.days_until <= 1 ? '<span class="badge urgent">紧急</span>' : (b.days_until <= 3 ? '<span class="badge warning">注意</span>' : '');
    var daysCls = b.days_until <= 1 ? "urgent" : (b.days_until <= 3 ? "warning" : (b.days_until <= 7 ? "attention" : "normal"));
    var daysText = b.days_until === 0 ? "今天到期" : (b.days_until === 1 ? "明天到期" : b.days_until + "天后");
    return '<div class="bill-card status-' + b.status + '"><div class="bill-left"><div class="bank-icon">' + icon + '</div><div class="bill-info"><div class="bank-name">' + b.bank + badge + '</div><div class="due-date">到期日：' + b.due_date + '</div></div></div><div class="bill-right"><div class="bill-amount">' + fmt(b.amount) + '</div><div class="bill-days ' + daysCls + '">' + daysText + '</div></div></div>';
  }

  var urgentList = document.getElementById("urgentList");
  if (DATA.urgent_bills.length === 0) {
    urgentList.innerHTML = '<div class="empty-state"><div class="icon">&#x1F389;</div><div>15天内没有待还款账单</div></div>';
  } else {
    urgentList.innerHTML = DATA.urgent_bills.map(billCard).join("");
  }

  var overdueList = document.getElementById("overdueList");
  if (DATA.overdue_unconfirmed && DATA.overdue_unconfirmed.length > 0) {
    overdueList.innerHTML = DATA.overdue_unconfirmed.map(function(b) {
      var daysText = "已逾期 " + b.overdue_days + " 天";
      return '<div class="bill-card status-warning"><div class="bill-left"><div class="bank-icon">' + b.bank.charAt(0) + '</div><div class="bill-info"><div class="bank-name">' + b.bank + ' <span class="badge warning">待核实</span></div><div class="due-date">到期日：' + b.due_date + '</div></div></div><div class="bill-right"><div class="bill-amount">' + fmt(b.amount) + '</div><div class="bill-days warning">' + daysText + '</div></div></div>';
    }).join("");
  } else {
    overdueList.innerHTML = '<div class="empty-state"><div class="icon">&#x2705;</div><div>无超过宽限期未确认账单</div></div>';
  }

  var allList = document.getElementById("allList");
  if (DATA.all_bills.length === 0) {
    allList.innerHTML = '<div class="empty-state"><div class="icon">&#x1F4ED;</div><div>暂无账单数据</div></div>';
  } else {
    allList.innerHTML = DATA.all_bills.map(billCard).join("");
  }
}

function esc(s) { return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }

function renderSms() {
  var box = document.getElementById("smsSection");
  var sms = DATA.sms_cards;
  if (!sms || !sms.cards || sms.cards.length === 0) {
    box.innerHTML = '<div class="empty-state"><div class="icon">&#x1F4F2;</div><div>暂无短信额度数据（sms_ingest 运行并收到短信后自动出现）</div></div>';
    return;
  }
  var html = '';
  var totalAvail = 0, totalLimit = 0, hasLimit = false;
  sms.cards.forEach(function(c) {
    if (c.available_limit != null) { totalAvail += c.available_limit; hasLimit = true; }
    if (c.total_limit != null) totalLimit += c.total_limit;
  });
  if (hasLimit) {
    var usage = (totalLimit > 0) ? ((1 - totalAvail / totalLimit) * 100).toFixed(2) + '%' : '-';
    html += '<div class="sms-grid"><div class="sms-card" style="border-color:#22c55e">'
          + '<div class="sms-bank">📊 合计（' + sms.cards.length + ' 张卡）</div>'
          + '<div class="sms-limit">' + fmt(totalAvail) + '</div>'
          + '<div class="sms-sub">总额度 ' + (totalLimit > 0 ? fmt(totalLimit) : '-') + ' · 使用率 ' + usage + '</div>'
          + '</div></div>';
  }
  html += '<div class="sms-grid">';
  sms.cards.forEach(function(c) {
    var limit = (c.available_limit != null) ? fmt(c.available_limit) : "待短信更新";
    var limitCls = (c.available_limit != null) ? "" : "na";
    var tail = c.last4 ? "尾号" + c.last4 : "未登记尾号";
    var sub = [];
    if (c.total_limit != null && c.available_limit != null) {
      sub.push("总额度 " + fmt(c.total_limit) + " · 使用 " + ((1 - c.available_limit / c.total_limit) * 100).toFixed(1) + "%");
    } else if (c.total_limit != null) {
      sub.push("总额度 " + fmt(c.total_limit));
    }
    if (c.statement_balance != null) sub.push("本期应还 " + fmt(c.statement_balance));
    if (c.min_due != null) sub.push("最低 " + fmt(c.min_due));
    if (c.due_date) sub.push("还款日 " + c.due_date);
    html += '<div class="sms-card"><div class="sms-bank">' + esc(c.bank) + ' <span style="color:#64748b;font-size:12px">' + tail + '</span></div>'
          + '<div class="sms-limit ' + limitCls + '">' + limit + '</div>'
          + (sub.length ? '<div class="sms-sub">' + esc(sub.join(" · ")) + '</div>' : '')
          + '<div class="sms-ts">更新于 ' + esc(c.event_ts || "-") + (c.source ? ' · ' + esc(c.source) : '') + '</div></div>';
  });
  html += '</div>';
  if (sms.loans && sms.loans.length > 0) {
    html += '<div class="sms-loans">';
    sms.loans.forEach(function(l) {
      html += '<div class="loan-line"><span>' + esc(l.bank) + (l.note ? "（" + esc(l.note) + "）" : "") + ' 最近扣款</span><span>' + (l.amount != null ? fmt(l.amount) : "-") + ' @ ' + esc(l.event_ts || "-") + '</span></div>';
    });
    html += '</div>';
  }
  html += '<div style="font-size:11px;color:#475569;margin-bottom:16px">数据来源：银行短信解析（1-5 分钟延迟），账单金额仍以邮件账单为权威源。更新于 ' + esc(sms.updated_at || "-") + '</div>';
  box.innerHTML = html;
}

renderSms();
render();
</script>
</body>
</html>'''


if __name__ == "__main__":
    generate_dashboard()
