import json
import secrets
import hmac
import asyncio
from datetime import datetime, timedelta
from sqlalchemy import func, or_

from flask import render_template, request, flash, redirect, url_for, session, current_app
from app import db
from app.models import BotGroup, SystemConfig, UserReport, ReportWebUpload
from . import report_admin_bp
from .web_service import format_shanghai, shanghai_day_range_to_utc
from .web_security import SecurityError

_SIMPLE_CONFIG_KEYS = ['admin_group_id', 'report_channel', 'report_push_template', 'report_photo_prompt',
                       'report_approval_points', 'report_points_group_id']

_DEFAULTS = {
    'admin_group_id': '',
    'report_channel': '',
    'report_push_template': '📋 <b>认证用户报告 #{report_id}</b>\n\n{answers}',
    'report_require_photo': 'true',
    'report_push_media': 'true',
    'report_photo_prompt': '请发送预约聊天截图或付款截图 📷（必填）',
    'report_approval_points': '0',
    'report_points_group_id': '',
}

_DEFAULT_QUESTIONS = [
    {"text": "请问故障发生的时间是？", "required": True,
     "hint": "例如：2024-01-15 14:30"},
    {"text": "请描述具体的故障现象？", "required": True,
     "hint": "例如：设备无法启动，屏幕显示错误代码 E01"},
    {"text": "最终的处理结果是什么？", "required": True,
     "hint": "例如：已更换电源模块，设备恢复正常"},
]


def _scoped_key(key: str, clone_id) -> str:
    """Return a clone-scoped config key, or the bare key for the main bot."""
    if clone_id:
        return f'clone_{clone_id}_{key}'
    return key


@report_admin_bp.context_processor
def inject_context():
    """Provide the same template context as core_bp so base.html renders correctly."""
    data = {'all_groups': []}
    if session.get('logged_in'):
        clone_id = session.get('clone_id')
        data['all_groups'] = BotGroup.query.filter_by(clone_id=clone_id).order_by(
            BotGroup.is_active.desc(), BotGroup.updated_at.desc()
        ).all()
    gid = session.get('current_group_id')
    if gid:
        data['current_group'] = BotGroup.query.get(gid)
    return data


@report_admin_bp.route('/report_settings', methods=['GET', 'POST'])
def report_settings():
    if not session.get('logged_in'):
        return redirect('/core/')

    clone_id = session.get('clone_id')

    if request.method == 'POST':
        # Save simple text config keys
        for key in _SIMPLE_CONFIG_KEYS:
            val = request.form.get(key, '').strip()
            SystemConfig.set_value(_scoped_key(key, clone_id), val)

        # Save push media toggle (checkbox: present = true, absent = false)
        push_media = 'true' if request.form.get('report_push_media') else 'false'
        SystemConfig.set_value(_scoped_key('report_push_media', clone_id), push_media)

        # Save require photo toggle (checkbox: present = true, absent = false)
        require_photo = 'true' if request.form.get('report_require_photo') else 'false'
        SystemConfig.set_value(_scoped_key('report_require_photo', clone_id), require_photo)

        # Save dynamic questions submitted as serialised JSON from the form
        questions_raw = request.form.get('questions_json', '[]')
        try:
            questions = json.loads(questions_raw)
            # Normalise: keep only text + required, discard empty items
            questions = [
                {
                    "text": q.get("text", "").strip(),
                    "required": bool(q.get("required", True)),
                    "hint": q.get("hint", "").strip(),
                }
                for q in questions
                if q.get("text", "").strip()
            ]
        except (ValueError, TypeError):
            questions = _DEFAULT_QUESTIONS
        SystemConfig.set_value(_scoped_key('report_questions', clone_id),
                               json.dumps(questions, ensure_ascii=False))

        db.session.commit()
        flash('✅ 系统配置已保存！')
        return redirect(url_for('report_admin.report_settings'))

    # GET – load current settings
    current = {k: SystemConfig.get_value(_scoped_key(k, clone_id), _DEFAULTS.get(k, ''))
               for k in _SIMPLE_CONFIG_KEYS}
    current['report_push_media'] = SystemConfig.get_value(
        _scoped_key('report_push_media', clone_id), _DEFAULTS['report_push_media'])
    current['report_require_photo'] = SystemConfig.get_value(
        _scoped_key('report_require_photo', clone_id), _DEFAULTS['report_require_photo'])

    questions_json = SystemConfig.get_value(_scoped_key('report_questions', clone_id), '')
    try:
        questions = json.loads(questions_json) if questions_json else _DEFAULT_QUESTIONS
    except (ValueError, TypeError):
        questions = _DEFAULT_QUESTIONS

    return render_template(
        'admin_settings.html',
        settings=current,
        questions=questions,
        page='report_settings',
    )


from flask import abort, send_file
import io


def _require_admin():
    if not session.get('logged_in'):
        return redirect('/core/')
    return None


def _operator():
    operator_id = session.get('login_user_id')
    return operator_id, session.get('login_user_name') or str(operator_id or '后台管理员')


def _permanent_delete_report_chain(report, operator_id, operator_name):
    """Delete channel posts first, then purge report contents while keeping audit rows."""
    from app.modules.report import service as report_service
    from app.modules.report.web_routes import _ptb_app_for_clone

    reports = [report]
    seen = {report.id}
    # A supplement chain may have multiple published versions; purge the whole
    # chain so no old version remains in the channel or in the admin console.
    while True:
        children = UserReport.query.filter(
            UserReport.parent_report_id.in_(list(seen)),
            UserReport.clone_id == report.clone_id,
            UserReport.status != 'purged',
        ).all()
        added = 0
        for child in children:
            if child.id not in seen:
                reports.append(child)
                seen.add(child.id)
                added += 1
        if not added:
            break

    messages = []
    for item in reports:
        if item.channel_msg_id and item.channel_chat_id:
            key = (str(item.channel_chat_id), int(item.channel_msg_id))
            if key not in messages:
                messages.append(key)
    ptb_app, loop = _ptb_app_for_clone(report.clone_id)
    if messages and (ptb_app is None or loop is None or not loop.is_running()
                     or not getattr(ptb_app, 'running', False)):
        return False, '机器人未就绪，无法安全删除频道消息，报告未永久删除。'
    failed = []
    for chat_id, message_id in messages:
        async def _delete(chat_id=chat_id, message_id=message_id):
            return await ptb_app.bot.delete_message(chat_id=chat_id, message_id=message_id)
        try:
            asyncio.run_coroutine_threadsafe(_delete(), loop).result(timeout=30)
        except Exception as exc:
            if not report_service.telegram_message_already_gone(exc):
                failed.append(f'{chat_id}/{message_id}')
    if failed:
        return False, '部分频道消息删除失败（' + '、'.join(failed[:5]) + '），报告未永久删除。'

    now = datetime.utcnow()
    for item in reports:
        ReportWebUpload.query.filter_by(report_id=item.id).delete(synchronize_session=False)
        item.fault_time = None
        item.fault_desc = None
        item.process_result = None
        item.answers = None
        item.photo_file_id = None
        item.supplement_note = None
        item.status = 'purged'
        item.permanently_deleted_at = now
        item.permanently_deleted_by = operator_id
        item.permanently_deleted_by_name = operator_name
        item.deleted_previous_status = None
        item.is_latest_version = False
        _write_review_log(
            item, action='permanent_delete', from_status='deleted', to_status='purged',
            comment='永久删除后台报告和附件，并删除已记录的频道消息；审核日志、积分记录和发布记录保留',
        )
    db.session.commit()
    return True, f'已永久删除报告内容、附件和 {len(messages)} 条频道消息；审计日志、积分记录和发布记录已保留。'

def _report_csrf():
    session.setdefault('report_admin_csrf', secrets.token_urlsafe(32))
    return session['report_admin_csrf']


def _check_report_csrf():
    token = request.form.get('csrf', '')
    return bool(token and hmac.compare_digest(token, session.get('report_admin_csrf', '')))


def _write_review_log(report, *, action, from_status=None, to_status=None,
                      reason_code=None, reason_text=None, comment=None):
    from app.models import ReportReviewLog
    operator_id, operator_name = _operator()
    db.session.add(ReportReviewLog(
        report_id=report.id,
        clone_id=report.clone_id,
        operator_id=operator_id,
        operator_name=operator_name,
        action=action,
        from_status=from_status,
        to_status=to_status,
        reason_code=reason_code,
        reason_text=reason_text,
        comment=comment,
    ))


def _owned_report_or_404(report_id, clone_id):
    from app.models import UserReport
    from app.modules.report.web_service import admin_may_view_report
    report = db.session.get(UserReport, report_id)
    if report is None or not admin_may_view_report(report, clone_id):
        abort(404)
    return report


def _submitter_message(report, message=None):
    if message:
        return message
    if report.status == 'approved':
        from app.modules.report import service as report_service
        prefix = '您补充的资料' if getattr(report, 'parent_report_id', None) else '您提交的报告'
        text = f'🎉 {prefix} #{report.id} 已审核通过。'
        channel = (getattr(report, 'channel_chat_id', None) or '').strip()
        if report.channel_msg_id and channel and not getattr(report, 'channel_msg_deleted', False):
            link = report_service.build_channel_link(channel, report.channel_msg_id)
            text += f'\n\n👉 <a href="{link}">点击查看已发布报告</a>'
        return text
    reason = (report.rejection_reason_text or '').strip()
    if report.status == 'need_more_info':
        prefix = '您补充的资料' if getattr(report, 'parent_report_id', None) else '您提交的报告'
        text = f'📝 {prefix} #{report.id} 仍需要补充资料。'
        if reason:
            text += f'\n\n管理员说明：\n{reason}'
        text += '\n\n请补充后重新提交。'
        return text
    prefix = '您补充的资料' if getattr(report, 'parent_report_id', None) else '您提交的报告'
    text = f'❌ {prefix} #{report.id} 未通过审核。'
    if reason:
        text += f'\n\n管理员说明：\n{reason}'
    text += '\n\n如需再次提交，请根据说明补充完整资料。'
    return text


def _notify_report_submitter(report, message=None):
    """Send a web-admin decision without silently retrying ambiguous sends."""
    if not report.submitter_id:
        report.submitter_notify_status = 'skipped'
        _write_review_log(report, action='notify_submitter', comment='skipped：没有提交人')
        db.session.commit()
        return True, 'no_submitter'
    from app.modules.report.web_routes import _ptb_app_for_clone
    ptb_app, loop = _ptb_app_for_clone(report.clone_id)
    if ptb_app is None or loop is None or not loop.is_running() or not getattr(ptb_app, 'running', False):
        report.submitter_notify_status = 'failed'
        report.submitter_notify_error = 'bot_not_ready'
        report.submitter_notify_attempts = (report.submitter_notify_attempts or 0) + 1
        _write_review_log(report, action='notify_submitter', comment='failed：机器人未就绪')
        db.session.commit()
        return False, 'bot_not_ready'
    report.submitter_notify_status = 'sending'
    report.submitter_notify_attempts = (report.submitter_notify_attempts or 0) + 1
    report.submitter_notify_error = None
    db.session.commit()
    reply_markup = None
    if report.status == 'need_more_info':
        try:
            from telegram import InlineKeyboardMarkup, InlineKeyboardButton
            from app.modules.report.bot import _webapp_button
            buttons = []
            button = _webapp_button(
                report.clone_id, 'supplement', report.user_id,
                '补充资料', flask_app=current_app._get_current_object(),
                report_id=report.id,
            )
            if button:
                buttons.append([button])
            # The deep link is deliberately kept alongside the Mini App so a
            # user can fall back to the native conversation flow.
            ptb_app_for_link, _ = _ptb_app_for_clone(report.clone_id)
            bot_username = getattr(getattr(ptb_app_for_link, 'bot', None), 'username', None)
            if bot_username:
                buttons.append([InlineKeyboardButton(
                    '在 Telegram 对话中补充',
                    url=f'https://t.me/{bot_username}?start=report_supplement_{report.id}',
                )])
            if buttons:
                reply_markup = InlineKeyboardMarkup(buttons)
        except Exception:
            logger.exception('failed to build supplement webapp button')
    async def _send():
        return await ptb_app.bot.send_message(
            chat_id=report.submitter_id, text=_submitter_message(report, message),
            parse_mode='HTML', reply_markup=reply_markup)
    try:
        asyncio.run_coroutine_threadsafe(_send(), loop).result(timeout=30)
    except Exception as exc:
        report.submitter_notify_status = 'unknown'
        report.submitter_notify_error = str(exc)[:200]
        _write_review_log(report, action='notify_submitter', comment='unknown：发送结果未知')
        db.session.commit()
        return False, 'delivery_unknown'
    report.submitter_notify_status = 'notified'
    report.submitter_notify_error = None
    _write_review_log(report, action='notify_submitter', comment='notified：提交人通知已发送')
    db.session.commit()
    return True, 'ok'


def _admin_approve_report(report, clone_id):
    """Approve from the web admin while reusing the Telegram publish primitives."""
    from app.models import UserReport, SystemConfig, UserPoints, PointsLog, BotGroup, GroupMember, GroupUser
    from app.modules.report import service as report_service
    from app.modules.report.web_routes import _ptb_app_for_clone

    claim = report_service.claim_for_approve(db, UserReport, report.id)
    if claim.status != 'claimed':
        return claim, None

    channel = SystemConfig.get_value(report_service.scoped_key('report_channel', clone_id), '').strip()
    channel_msg_id = claim.channel_msg_id if report_service.should_skip_publish(claim) else None
    channel_chat_used = claim.channel_chat_id if channel_msg_id else None
    ptb_app, loop = _ptb_app_for_clone(clone_id)

    if channel and not channel_msg_id:
        if ptb_app is None or loop is None or not loop.is_running() or not getattr(ptb_app, 'running', False):
            report_service.release_approve_claim(db, UserReport, report.id)
            return report_service.ActionResult('failed', '机器人尚未就绪，报告仍为待审核，请稍后重试。'), None

        target_member = report_service.find_member_for_bot(
            GroupMember=GroupMember, GroupUser=GroupUser, BotGroup=BotGroup,
            bot_clone_id=clone_id, user_id=report.user_id,
        )
        submitter_member = report_service.find_member_for_bot(
            GroupMember=GroupMember, GroupUser=GroupUser, BotGroup=BotGroup,
            bot_clone_id=clone_id, user_id=report.submitter_id,
        ) if report.submitter_id else None
        template = SystemConfig.get_value(
            report_service.scoped_key('report_push_template', clone_id),
            '📋 <b>认证用户报告 #{report_id}</b>\n\n{answers}',
        )
        body = report_service.build_push_caption(
            template, report.id, report_service.parse_answers(report)
        )
        caption = report_service.build_contact_caption(
            body,
            report_service.compact_contact_identity(report.user_id, member=target_member),
            report_service.compact_contact_identity(report.submitter_id, member=submitter_member)
            if report.submitter_id else None,
        )
        push_media = SystemConfig.get_value(
            report_service.scoped_key('report_push_media', clone_id), 'true'
        ).lower() != 'false'

        async def _send():
            if push_media and report.photo_file_id:
                return await ptb_app.bot.send_photo(
                    chat_id=channel, photo=report.photo_file_id,
                    caption=caption, parse_mode='HTML',
                )
            return await ptb_app.bot.send_message(
                chat_id=channel, text=caption, parse_mode='HTML',
            )

        try:
            sent = asyncio.run_coroutine_threadsafe(_send(), loop).result(timeout=30)
        except TimeoutError:
            # A timeout can mean Telegram accepted the message. Do not blindly
            # retry; keep the claim and mark the publish result as unknown.
            report.publish_status = 'unknown'
            db.session.commit()
            return report_service.ActionResult(
                'publish_unknown',
                '频道发布结果未知，请先核对频道后再重试，避免重复发布。',
                report_status='pending',
            ), None
        except Exception:
            report_service.release_approve_claim(db, UserReport, report.id)
            return report_service.ActionResult(
                'failed', '频道发布失败，报告仍为待审核，可再次点击通过重试。',
                report_status='pending',
            ), None

        recorded = report_service.record_published_channel(
            db, UserReport, report.id, sent.message_id, channel,
        )
        if recorded.status == 'lost_race':
            try:
                asyncio.run_coroutine_threadsafe(
                    ptb_app.bot.delete_message(chat_id=channel, message_id=sent.message_id), loop
                ).result(timeout=30)
            except Exception:
                pass
            channel_msg_id = recorded.channel_msg_id
            channel_chat_used = recorded.channel_chat_id
        elif recorded.status != 'ok':
            report.publish_status = 'unknown'
            db.session.commit()
            return report_service.ActionResult(
                'publish_unknown', recorded.message or '频道消息已发送但登记失败，请勿重复发布。',
                report_status='pending',
            ), None
        else:
            channel_msg_id = recorded.channel_msg_id
            channel_chat_used = recorded.channel_chat_id

    try:
        reward_pts = int(SystemConfig.get_value(
            report_service.scoped_key('report_approval_points', clone_id), '0'
        ) or '0')
    except (TypeError, ValueError):
        reward_pts = 0
    points_group = SystemConfig.get_value(
        report_service.scoped_key('report_points_group_id', clone_id), ''
    ).strip()
    try:
        result = report_service.finalize_approve(
            db, report, clone_id,
            channel_msg_id=channel_msg_id,
            channel_chat_id=channel_chat_used or (channel if channel_msg_id else ''),
            UserPoints=UserPoints, PointsLog=PointsLog, BotGroup=BotGroup,
            reward_pts=reward_pts, points_group_chat_id=points_group,
        )
    except Exception:
        db.session.rollback()
        report_service.release_approve_claim(db, UserReport, report.id)
        return report_service.ActionResult(
            'finalize_failed',
            '频道消息已登记，但审核完成或积分发放未完成；可再次点击通过完成审核，不会重复发帖。',
            report_status='pending', channel_msg_id=channel_msg_id,
            channel_chat_id=channel_chat_used or channel,
        ), channel
    if result.status == 'ok':
        _write_review_log(
            report, action='approve', from_status='pending', to_status='approved',
            comment='后台通过并发布' if result.published else '后台通过（未发布频道）',
        )
        db.session.commit()
    return result, channel


def _admin_reconcile_publish(report, clone_id, resolution, channel_msg_id=None, channel_chat_id=None):
    """Resolve an unknown Telegram publish without sending a second message."""
    from app.models import UserReport, SystemConfig, UserPoints, PointsLog, BotGroup
    from app.modules.report import service as report_service

    if report.publish_status != 'unknown':
        return report_service.ActionResult('refused', '当前报告不是待核对的未知发布状态。'), None

    if resolution == 'not_found':
        report.publish_status = 'not_published'
        report.approve_claimed_at = None
        _write_review_log(
            report, action='reconcile_publish', from_status=report.status,
            to_status=report.status, comment='管理员确认频道未发布，允许重新审核发布',
        )
        db.session.commit()
        return report_service.ActionResult(
            'reset_for_retry', '已确认频道没有该报告消息，现在可以重新点击通过并发布。',
            report_status=report.status,
        ), None

    try:
        msg_id = int(channel_msg_id)
    except (TypeError, ValueError):
        return report_service.ActionResult('refused', '频道消息 ID 必须是正整数。'), None
    if msg_id <= 0 or not str(channel_chat_id or '').strip():
        return report_service.ActionResult('refused', '请填写频道和已存在的频道消息 ID。'), None

    recorded = report_service.record_published_channel(
        db, UserReport, report.id, msg_id, str(channel_chat_id).strip(),
    )
    if recorded.status not in ('ok',):
        return recorded, str(channel_chat_id).strip()

    try:
        reward_pts = int(SystemConfig.get_value(
            report_service.scoped_key('report_approval_points', clone_id), '0'
        ) or '0')
    except (TypeError, ValueError):
        reward_pts = 0
    points_group = SystemConfig.get_value(
        report_service.scoped_key('report_points_group_id', clone_id), ''
    ).strip()
    result = report_service.finalize_approve(
        db, report, clone_id,
        channel_msg_id=recorded.channel_msg_id,
        channel_chat_id=recorded.channel_chat_id,
        UserPoints=UserPoints, PointsLog=PointsLog, BotGroup=BotGroup,
        reward_pts=reward_pts, points_group_chat_id=points_group,
    )
    if result.status == 'ok':
        _write_review_log(
            report, action='reconcile_publish', from_status='pending',
            to_status='approved', comment=f'补登记已存在频道消息 #{msg_id}，未重复发布',
        )
        db.session.commit()
    return result, str(channel_chat_id).strip()


def _parse_admin_filters(clone_id):
    from app.modules.report.web_service import admin_reports_query
    from app.models import UserReport, GroupMember, GroupUser, BotGroup
    from app.modules.report import service as report_service

    raw_target = (request.args.get('target') or '').strip()
    report_id_raw = (request.args.get('report_id') or '').strip()
    status = (request.args.get('status') or '').strip()
    date_from_s = (request.args.get('date_from') or '').strip()
    date_to_s = (request.args.get('date_to') or '').strip()
    queue = (request.args.get('queue') or '').strip()
    version = (request.args.get('version') or '').strip()
    sort = (request.args.get('sort') or 'newest').strip()
    alert = (request.args.get('alert') or '').strip()
    trash = (request.args.get('trash') or '').strip()
    if status == 'deleted':
        trash = '1'
    try:
        page = max(1, int(request.args.get('page') or 1))
    except (TypeError, ValueError):
        page = 1

    target_user_id = None
    report_id = None
    if report_id_raw:
        try:
            report_id = max(1, int(report_id_raw))
        except (TypeError, ValueError):
            report_id_raw = ''
    target_notice = ''
    if raw_target:
        username = None
        if raw_target.startswith('@'):
            username = raw_target[1:].strip()
        elif raw_target.lstrip('-').isdigit():
            try:
                target_user_id = int(raw_target)
            except ValueError:
                target_user_id = None
        else:
            username = raw_target
        if username and target_user_id is None:
            member = report_service.find_member_for_bot(
                GroupMember=GroupMember, GroupUser=GroupUser, BotGroup=BotGroup,
                bot_clone_id=clone_id, username=username,
            )
            if member is None:
                target_notice = f'未在当前机器人范围内找到用户 {raw_target}。'
                target_user_id = -1  # force empty
            else:
                target_user_id = member.user_id
        elif raw_target and target_user_id is None:
            target_notice = '请输入数字 ID 或用户名。'
            target_user_id = -1

    if status not in ('', 'pending', 'reviewing', 'need_more_info', 'approved', 'rejected', 'archived', 'superseded', 'deleted'):
        status = ''

    date_from = date_to = None
    try:
        date_from, date_to = shanghai_day_range_to_utc(date_from_s, date_to_s)
    except SecurityError:
        date_from = date_to = None
        target_notice = (target_notice + ' 日期格式无效。').strip()

    query = admin_reports_query(
        UserReport, clone_id=clone_id, target_user_id=target_user_id if target_user_id and target_user_id > 0 else (target_user_id if target_user_id == -1 else None),
        status=status or None, date_from=date_from, date_to=date_to,
    )
    if target_user_id == -1:
        query = query.filter(UserReport.id == -1)
    if trash == '1':
        query = query.filter(UserReport.deleted_at.is_not(None), UserReport.status != 'purged')
    else:
        query = query.filter(UserReport.deleted_at.is_(None))
    if report_id:
        query = query.filter(UserReport.id == report_id)
    if alert == '1':
        query = query.filter(or_(
            UserReport.notify_status.in_(['failed', 'unknown']),
            UserReport.submitter_notify_status.in_(['failed', 'unknown']),
            UserReport.publish_status.in_(['failed', 'unknown']),
        ))
    if version == 'latest':
        query = query.filter(UserReport.is_latest_version.is_(True))
    elif version == 'original':
        query = query.filter(UserReport.parent_report_id.is_(None))
    elif version == 'supplements':
        query = query.filter(UserReport.parent_report_id.is_not(None))
    elif status != 'superseded' and trash != '1':
        # Operational queues and counters represent the current version only;
        # history remains available through the explicit version filters.
        query = query.filter(UserReport.is_latest_version.is_(True))
    operator_id, _ = _operator()
    if queue == 'mine':
        query = query.filter(UserReport.assigned_admin_id == operator_id).filter(
            UserReport.status.in_(['pending', 'reviewing'])
        )
    elif queue == 'unassigned':
        query = query.filter(UserReport.assigned_admin_id.is_(None)).filter(
            UserReport.status.in_(['pending', 'reviewing'])
        )
    elif queue == 'overdue':
        query = query.filter(
            UserReport.status.in_(['pending', 'reviewing']),
            UserReport.created_at <= datetime.utcnow() - timedelta(hours=2),
        )
    if sort == 'priority':
        query = query.order_by(None).order_by(UserReport.priority.desc(), UserReport.created_at.asc(), UserReport.id.asc())
    elif sort == 'oldest':
        query = query.order_by(None).order_by(UserReport.created_at.asc(), UserReport.id.asc())
    else:
        sort = 'newest'
    return {
        'query': query,
        'target': raw_target,
        'report_id': report_id_raw,
        'status': status,
        'date_from': date_from_s,
        'date_to': date_to_s,
        'page': page,
        'notice': target_notice,
        'queue': queue if queue in ('mine', 'unassigned', 'overdue') else '',
        'version': version if version in ('latest', 'original', 'supplements') else '',
        'sort': sort,
        'alert': alert if alert == '1' else '',
        'trash': trash if trash == '1' else '',
    }


@report_admin_bp.route('/reports/dashboard')
def report_dashboard():
    """Operational metrics for the current bot scope, using latest versions."""
    gate = _require_admin()
    if gate:
        return gate
    from app.models import UserReport, ReportReviewLog
    clone_id = session.get('clone_id')
    base = UserReport.query.filter(
        UserReport.owner_known.is_(True), UserReport.is_latest_version.is_(True),
        UserReport.deleted_at.is_(None),
    )
    base = base.filter(UserReport.clone_id == int(clone_id)) if clone_id else base.filter(UserReport.clone_id.is_(None))
    rows = base.all()
    status_counts = {}
    for row in rows:
        status_counts[row.status] = status_counts.get(row.status, 0) + 1
    decided = [r for r in rows if r.review_started_at and r.reviewed_at]
    avg_review_minutes = round(sum((r.reviewed_at - r.review_started_at).total_seconds() for r in decided) / 60 / len(decided), 1) if decided else 0
    notify_failed = sum(1 for r in rows if r.submitter_notify_status in ('failed', 'unknown'))
    publish_failed = sum(1 for r in rows if r.publish_status in ('failed', 'unknown'))
    logs = ReportReviewLog.query.filter(ReportReviewLog.action.in_(['approve', 'reject', 'request_info']))
    if clone_id:
        logs = logs.filter(ReportReviewLog.clone_id == int(clone_id))
    operator_counts = {}
    for log in logs.all():
        name = log.operator_name or str(log.operator_id or '未知管理员')
        operator_counts[name] = operator_counts.get(name, 0) + 1
    return render_template('admin_dashboard.html', page='report_dashboard', total=len(rows),
                           status_counts=status_counts, avg_review_minutes=avg_review_minutes,
                           notify_failed=notify_failed, publish_failed=publish_failed,
                           operator_counts=sorted(operator_counts.items(), key=lambda x: (-x[1], x[0])))


@report_admin_bp.route('/reports')
def report_list():
    gate = _require_admin()
    if gate:
        return gate
    clone_id = session.get('clone_id')
    from app.models import UserReport, GroupMember, GroupUser, BotGroup
    from app.modules.report import service as report_service

    filters = _parse_admin_filters(clone_id)
    page = filters['page']
    per_page = 20
    pagination = filters['query'].paginate(page=page, per_page=per_page, error_out=False)
    stats_query = filters['query'].order_by(None).with_entities(
        UserReport.status, func.count(UserReport.id)
    ).group_by(UserReport.status).all()
    stats = {'pending': 0, 'approved': 0, 'rejected': 0, 'need_more_info': 0, 'superseded': 0}
    for status_value, count in stats_query:
        stats[status_value] = count
    base_queue = db.session.query(UserReport).filter(
        UserReport.owner_known.is_(True), UserReport.deleted_at.is_(None)
    )
    if clone_id:
        base_queue = base_queue.filter(UserReport.clone_id == int(clone_id))
    else:
        base_queue = base_queue.filter(UserReport.clone_id.is_(None))
    operator_id, _ = _operator()
    now = datetime.utcnow()
    queue_stats = {
        'mine': base_queue.filter(UserReport.assigned_admin_id == operator_id,
                                  UserReport.status.in_(['pending', 'reviewing'])).count(),
        'unassigned': base_queue.filter(UserReport.assigned_admin_id.is_(None),
                                        UserReport.status.in_(['pending', 'reviewing'])).count(),
        'overdue': base_queue.filter(UserReport.status.in_(['pending', 'reviewing']),
                                     UserReport.created_at <= now - timedelta(hours=2)).count(),
    }
    rows = []
    for r in pagination.items:
        member = report_service.find_member_for_bot(
            GroupMember=GroupMember, GroupUser=GroupUser, BotGroup=BotGroup,
            bot_clone_id=clone_id, user_id=r.user_id,
        )
        rows.append({
            'report': r,
            'target': report_service.format_user_identity(r.user_id, member=member),
            'created': format_shanghai(r.created_at),
            'submitter_id': r.submitter_id,
            'publish_status': ('deleted' if r.channel_msg_deleted else 'published') if r.channel_msg_id else (r.publish_status or 'not_published'),
            'overdue': r.status in ('pending', 'reviewing') and r.created_at <= now - timedelta(hours=2),
            'waiting_minutes': max(0, int((now - r.created_at).total_seconds() // 60)) if r.created_at else 0,
            'alert': r.notify_status in ('failed', 'unknown') or r.submitter_notify_status in ('failed', 'unknown') or r.publish_status in ('failed', 'unknown'),
            'assigned_admin_name': r.assigned_admin_name,
        })
    session_csrf = _report_csrf()
    return render_template(
        'admin_list.html',
        page='report_list',
        rows=rows,
        pagination=pagination,
        filters=filters,
        stats=stats,
        queue_stats=queue_stats,
        report_csrf=session_csrf,
    )


@report_admin_bp.route('/reports/<int:report_id>')
def report_detail(report_id):
    gate = _require_admin()
    if gate:
        return gate
    clone_id = session.get('clone_id')
    from app.models import UserReport, GroupMember, GroupUser, BotGroup, SystemConfig, ReportReviewLog, ReportInternalNote
    from app.modules.report import service as report_service
    from app.modules.report.web_service import admin_may_view_report

    r = UserReport.query.get(report_id)
    if r is None or not admin_may_view_report(r, clone_id):
        abort(404)
    target_member = report_service.find_member_for_bot(
        GroupMember=GroupMember, GroupUser=GroupUser, BotGroup=BotGroup,
        bot_clone_id=clone_id, user_id=r.user_id,
    )
    submitter_member = None
    if r.submitter_id:
        submitter_member = report_service.find_member_for_bot(
            GroupMember=GroupMember, GroupUser=GroupUser, BotGroup=BotGroup,
            bot_clone_id=clone_id, user_id=r.submitter_id,
        )
    fallback_channel = SystemConfig.get_value(
        report_service.scoped_key('report_channel', clone_id), ''
    )
    channel = report_service.channel_identity_for_view(r, fallback_channel)
    link = ''
    if r.channel_msg_id and channel and not r.channel_msg_deleted:
        link = report_service.build_channel_link(channel, r.channel_msg_id)
    session.setdefault('report_notify_csrf', secrets.token_urlsafe(32))
    session_csrf = _report_csrf()
    logs = ReportReviewLog.query.filter_by(report_id=r.id).order_by(ReportReviewLog.created_at.desc(), ReportReviewLog.id.desc()).all()
    notes = ReportInternalNote.query.filter_by(report_id=r.id, is_deleted=False).order_by(ReportInternalNote.created_at.desc(), ReportInternalNote.id.desc()).all()
    versions = report_service.report_version_chain(UserReport, r, clone_id)
    previous_version = None
    for index, version in enumerate(versions):
        if version.id == r.id and index > 0:
            previous_version = versions[index - 1]
            break
    return render_template(
        'admin_detail.html',
        page='report_list',
        report=r,
        answers=report_service.parse_answers(r),
        target=report_service.format_user_identity(r.user_id, member=target_member),
        submitter=report_service.format_user_identity(r.submitter_id, member=submitter_member) if r.submitter_id else '',
        created=format_shanghai(r.created_at),
        channel_link=link,
        has_photo=bool(r.photo_file_id),
        notify_csrf=session['report_notify_csrf'],
        report_csrf=session_csrf,
        review_logs=logs,
        internal_notes=notes,
        versions=versions,
        version_diff=report_service.version_diff(previous_version, r),
    )


@report_admin_bp.route('/reports/<int:report_id>/action', methods=['POST'])
def report_action(report_id):
    gate = _require_admin()
    if gate:
        return gate
    if not _check_report_csrf():
        abort(403)
    clone_id = session.get('clone_id')
    report = _owned_report_or_404(report_id, clone_id)
    action = (request.form.get('action') or '').strip()
    old_status = report.status
    reason_code = (request.form.get('reason_code') or '').strip()[:50] or None
    reason_text = (request.form.get('reason_text') or '').strip()[:2000] or None
    comment = (request.form.get('comment') or '').strip()[:4000] or None
    operator_id, operator_name = _operator()

    if action == 'add_note':
        if not comment:
            flash('请输入备注内容。', 'warning')
        else:
            from app.models import ReportInternalNote
            db.session.add(ReportInternalNote(
                report_id=report.id, clone_id=clone_id, admin_id=operator_id,
                admin_name=operator_name, content=comment,
            ))
            _write_review_log(report, action='add_note', comment=comment)
            db.session.commit()
            flash('内部备注已添加。', 'success')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))

    if action == 'set_priority':
        try:
            report.priority = max(0, min(9, int(request.form.get('priority', '0'))))
        except (TypeError, ValueError):
            flash('优先级无效。', 'warning')
            return redirect(url_for('report_admin.report_detail', report_id=report.id))
        _write_review_log(report, action='set_priority', comment=f'优先级：{report.priority}')
        db.session.commit()
        flash('优先级已更新。', 'success')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))

    if action == 'assign':
        report.assigned_admin_id = operator_id
        report.assigned_admin_name = operator_name
        _write_review_log(report, action='assign', comment=f'分配给：{operator_name}')
        db.session.commit()
        flash('报告已分配给当前管理员。', 'success')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))

    if action == 'trash':
        if report.deleted_at is not None or report.status == 'deleted':
            flash('报告已经在回收站中。', 'warning')
        else:
            report.deleted_previous_status = report.status
            report.deleted_at = datetime.utcnow()
            report.deleted_by = operator_id
            report.deleted_by_name = operator_name
            report.status = 'deleted'
            _write_review_log(report, action='trash', from_status=old_status,
                              to_status='deleted', comment='报告已移入回收站，频道消息和审核记录保留')
            db.session.commit()
            flash('报告已移入回收站，原有审核、版本和频道记录均已保留。', 'success')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))

    if action == 'permanent_delete':
        if report.status != 'deleted' or report.deleted_at is None:
            flash('只有回收站中的报告才能永久删除。', 'warning')
        elif request.form.get('permanent_delete_confirm', '').strip() != str(report.id):
            flash('永久删除确认编号不正确，未执行删除。', 'warning')
        else:
            ok, message = _permanent_delete_report_chain(report, operator_id, operator_name)
            flash(message, 'success' if ok else 'danger')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))
    if action == 'restore_trash':
        if report.deleted_at is None or report.status != 'deleted':
            flash('当前报告不在回收站中。', 'warning')
        else:
            restored = report.deleted_previous_status or 'archived'
            report.status = restored
            report.deleted_at = None
            report.deleted_by = None
            report.deleted_by_name = None
            report.deleted_previous_status = None
            _write_review_log(report, action='restore_trash', from_status='deleted',
                              to_status=restored, comment='报告已从回收站恢复')
            db.session.commit()
            flash('报告已恢复，当前状态：' + restored, 'success')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))

    if action == 'reconcile_publish':
        from app.modules.report import service as report_service
        if report.publish_status != 'unknown':
            flash('当前报告不需要频道发布核对。', 'warning')
            return redirect(url_for('report_admin.report_detail', report_id=report.id))
        resolution = (request.form.get('resolution') or '').strip()
        result, channel = _admin_reconcile_publish(
            report, clone_id, resolution,
            channel_msg_id=request.form.get('channel_msg_id'),
            channel_chat_id=request.form.get('channel_chat_id'),
        )
        if result.status == 'ok' and result.notify_submitter and report.submitter_id:
            notify_message = f'🎉 您提交的报告 #{report.id} 已审核通过。'
            if result.channel_msg_id and channel:
                link = report_service.build_channel_link(channel, result.channel_msg_id)
                notify_message += f'\n\n👉 <a href="{link}">点击查看已发布报告</a>'
            ok, reason = _notify_report_submitter(report, notify_message)
            if not ok and reason != 'no_submitter':
                flash('报告已恢复为通过，但提交人通知未确认送达，可在详情页重试。', 'warning')
        flash(result.message or '频道发布结果已更新。', 'success' if result.status in ('ok', 'reset_for_retry') else 'warning')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))

    if action == 'approve':
        from app.modules.report import service as report_service
        if report.status != 'pending':
            flash('当前状态不能通过，只有待审核报告可以执行此操作。', 'warning')
            return redirect(url_for('report_admin.report_detail', report_id=report.id))
        if report.publish_status == 'unknown':
            flash('频道发布结果未知，请先核对频道并人工确认，系统不会自动重发。', 'warning')
            return redirect(url_for('report_admin.report_detail', report_id=report.id))
        result, channel = _admin_approve_report(report, clone_id)
        if result.status == 'ok':
            message = result.message
            if result.notify_submitter and report.submitter_id:
                notify_message = f'🎉 您提交的报告 #{report.id} 已审核通过。'
                if result.published and result.channel_msg_id and channel:
                    link = report_service.build_channel_link(channel, result.channel_msg_id)
                    notify_message += f'\n\n👉 <a href="{link}">点击查看已发布报告</a>'
                if result.awarded_points:
                    notify_message += f'\n\n🎁 奖励积分：+{result.awarded_points}'
                ok, reason = _notify_report_submitter(report, notify_message)
                if not ok and reason != 'no_submitter':
                    flash('报告已通过，但提交人通知未确认送达，可在详情页重试。', 'warning')
            else:
                report.submitter_notify_status = 'skipped' if not report.submitter_id else report.submitter_notify_status
                db.session.commit()
            flash(message, 'success')
        else:
            flash(result.message or '后台通过失败，请稍后重试。', 'warning')
        return redirect(url_for('report_admin.report_detail', report_id=report.id))

    if action not in ('reject', 'request_info', 'archive', 'restore'):
        abort(400)
    if action == 'reject' and report.status not in ('pending', 'need_more_info'):
        flash('当前状态不能驳回。', 'warning')
    elif action == 'request_info' and report.status not in ('pending', 'reviewing'):
        flash('当前状态不能要求补充资料。', 'warning')
    elif action == 'archive' and report.status not in ('approved', 'rejected'):
        flash('只有已处理报告可以归档。', 'warning')
    elif action == 'restore' and report.status != 'archived':
        flash('当前报告不是已归档状态。', 'warning')
    else:
        if action in ('reject', 'request_info') and report.approve_claimed_at:
            flash('该报告正在由其他审核流程处理，请稍后重试。', 'warning')
            return redirect(url_for('report_admin.report_detail', report_id=report.id))
        if action == 'reject':
            report.status = 'rejected'
            report.reviewed_at = datetime.utcnow()
            report.rejection_reason_code = reason_code or 'other'
            report.rejection_reason_text = reason_text
        elif action == 'request_info':
            report.status = 'need_more_info'
            report.rejection_reason_code = reason_code or 'missing_info'
            report.rejection_reason_text = reason_text
        elif action == 'archive':
            report.status = 'archived'
        else:
            report.status = 'pending'
        _write_review_log(report, action=action, from_status=old_status,
                          to_status=report.status, reason_code=reason_code,
                          reason_text=reason_text, comment=comment)
        db.session.commit()
        notify_result = None
        if action in ('reject', 'request_info'):
            notify_result = _notify_report_submitter(report)
        flash({'reject': '报告已驳回。', 'request_info': '已标记为需要补充资料。',
               'archive': '报告已归档。', 'restore': '报告已恢复为待审核。'}[action], 'success')
        if notify_result and not notify_result[0] and notify_result[1] != 'no_submitter':
            flash('提交人通知未确认送达，可在详情页重试。', 'warning')
    return redirect(url_for('report_admin.report_detail', report_id=report.id))


@report_admin_bp.route('/reports/<int:report_id>/retry-submitter-notify', methods=['POST'])
def report_retry_submitter_notify(report_id):
    gate = _require_admin()
    if gate:
        return gate
    if not _check_report_csrf():
        abort(403)
    report = _owned_report_or_404(report_id, session.get('clone_id'))
    if report.status not in ('approved', 'rejected', 'need_more_info'):
        flash('当前状态不支持重试提交人通知。', 'warning')
    else:
        ok, reason = _notify_report_submitter(report)
        flash('提交人通知已发送。' if ok else f'提交人通知未确认送达（{reason}）。',
              'success' if ok else 'warning')
    return redirect(url_for('report_admin.report_detail', report_id=report.id))


@report_admin_bp.route('/reports/<int:report_id>/photo')
def report_photo(report_id):
    gate = _require_admin()
    if gate:
        return gate
    clone_id = session.get('clone_id')
    from app.models import UserReport
    from app.modules.report.web_service import admin_may_view_report
    r = UserReport.query.get(report_id)
    if r is None or not r.photo_file_id or not admin_may_view_report(r, clone_id):
        abort(404)
    from app.modules.report.web_routes import _ptb_app_for_clone
    import asyncio
    ptb_app, loop = _ptb_app_for_clone(clone_id)
    if ptb_app is None or loop is None:
        abort(503)

    async def _download():
        file = await ptb_app.bot.get_file(r.photo_file_id)
        buf = io.BytesIO()
        await file.download_to_memory(buf)
        return buf.getvalue()

    try:
        data = asyncio.run_coroutine_threadsafe(_download(), loop).result(timeout=30)
    except Exception:
        abort(502)
    return send_file(io.BytesIO(data), mimetype='image/jpeg', download_name=f'report-{report_id}.jpg')


@report_admin_bp.route('/reports/<int:report_id>/retry-notify', methods=['POST'])
def report_retry_notify(report_id):
    gate = _require_admin()
    if gate:
        return gate
    from app.models import UserReport
    from .web_service import admin_may_view_report
    from .web_routes import retry_report_notification
    csrf = request.form.get('csrf', '')
    if not csrf or not hmac.compare_digest(csrf, session.get('report_notify_csrf', '')):
        abort(403)
    report = db.session.get(UserReport, report_id)
    if report is None or not admin_may_view_report(report, session.get('clone_id')):
        abort(404)
    if report.status != 'pending' or report.notify_status not in ('pending', 'failed'):
        flash('不可重试：已投递或投递状态未知；请先核对审核群，避免重复消息。', 'warning')
    else:
        ok, reason = retry_report_notification(report)
        flash('审核群通知已投递。' if ok else f'通知未确认投递（{reason}），附件保留。',
              'success' if ok else 'warning')
    return redirect(url_for('report_admin.report_detail', report_id=report_id))
