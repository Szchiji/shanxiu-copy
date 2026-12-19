from datetime import datetime, date
from types import SimpleNamespace
from uuid import uuid4

from app.models import (
    BotGroup,
    CertifiedUserBusinessDay,
    CertifiedUserCheckinRecord,
    GroupUser,
)
from app.services.certified_business import record_first_valid_checkin


def _group(db, clone_id=None):
    group = BotGroup(
        chat_id=f'-100{uuid4().int % 100000000:08d}',
        title='Business admin test',
        type='supergroup',
        clone_id=clone_id,
    )
    db.session.add(group)
    db.session.commit()
    return group


def _login(client, clone_id=None):
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        if clone_id is not None:
            sess['clone_id'] = clone_id


def test_first_valid_checkin_records_attendance_and_opens_business_separately(db):
    group = _group(db)
    user = GroupUser(group_id=group.id, tg_id=712345, profile_data='{"name":"Alice"}')
    db.session.add(user)
    db.session.commit()
    checked_at = datetime(2026, 12, 20, 9, 30)
    business_date = date(2026, 12, 20)

    assert record_first_valid_checkin(
        user,
        checkin_date=business_date,
        checked_in_at=checked_at,
        source='command',
    ) is True

    attendance = CertifiedUserCheckinRecord.query.filter_by(
        group_id=group.id, tg_id=user.tg_id, checkin_date=business_date
    ).one()
    business = CertifiedUserBusinessDay.query.filter_by(
        group_id=group.id, tg_id=user.tg_id, business_date=business_date
    ).one()
    assert attendance.checked_in_at == checked_at
    assert attendance.source == 'command'
    assert business.is_open is True
    assert business.opened_at == checked_at
    assert attendance.id != business.id or attendance.__tablename__ != business.__tablename__
    assert user.checkin_time == checked_at
    assert user.online is True

    assert record_first_valid_checkin(
        user,
        checkin_date=business_date,
        checked_in_at=datetime(2026, 12, 20, 10, 0),
        source='keyword',
    ) is False
    assert CertifiedUserCheckinRecord.query.filter_by(
        group_id=group.id, tg_id=user.tg_id, checkin_date=business_date
    ).count() == 1
    assert CertifiedUserBusinessDay.query.filter_by(
        group_id=group.id, tg_id=user.tg_id, business_date=business_date
    ).count() == 1
    assert CertifiedUserBusinessDay.query.filter_by(
        group_id=group.id, tg_id=user.tg_id, business_date=business_date
    ).one().opened_at == checked_at


def test_business_admin_overview_returns_separate_daily_stats(client, db):
    group = _group(db, clone_id=3)
    user = GroupUser(group_id=group.id, tg_id=723456, profile_data='{"name":"Bob"}')
    db.session.add(user)
    db.session.commit()
    today = date(2026, 12, 20)
    record_first_valid_checkin(
        user,
        checkin_date=today,
        checked_in_at=datetime(2026, 12, 20, 11, 0),
        source='keyword',
    )
    _login(client, clone_id=3)

    page = client.get(f'/core/group/{group.id}/business_admin')
    response = client.get(
        f'/core/api/business_admin/overview?group_id={group.id}&date=2026-12-20'
    )
    data = response.get_json()
    page_text = page.get_data(as_text=True)

    assert page.status_code == 200
    assert 'YYCJ 运营台' in page_text
    assert f'/core/group/{group.id}/yycj_admin' in page_text
    assert f'/core/group/{group.id}/business_admin' in page_text
    assert '签到与营业' in page_text
    assert '上架（添加认证用户）' in page_text
    assert response.status_code == 200
    assert data['status'] == 'ok'
    assert data['summary'] == {
        'certified_users': 1,
        'today_checkins': 1,
        'business_open': 1,
    }
    assert data['users'][0]['checked_in_at'] == '2026-12-20T11:00:00'
    assert data['users'][0]['is_open'] is True
    assert data['users'][0]['checkin_source'] == 'keyword'


def test_business_admin_enforces_clone_scope(client, db):
    own = _group(db, clone_id=7)
    other = _group(db, clone_id=8)
    _login(client, clone_id=7)

    assert client.get(f'/core/group/{own.id}/business_admin').status_code == 200
    assert client.get(f'/core/group/{other.id}/business_admin').status_code == 403
    assert client.get(
        f'/core/api/business_admin/overview?group_id={other.id}'
    ).status_code == 403


def test_yycj_admin_sidebar_entry_redirects_to_telegram_deep_link(client, db, monkeypatch):
    from app.modules.core import routes as core_routes

    group = _group(db)
    _login(client)
    monkeypatch.setattr(
        core_routes,
        'global_ptb_app',
        SimpleNamespace(bot=SimpleNamespace(username='shanxiu_test_bot')),
    )

    response = client.get(f'/core/group/{group.id}/yycj_admin')

    assert response.status_code == 302
    assert response.location == 'https://t.me/shanxiu_test_bot?start=yycj_admin'


def test_certified_user_row_opens_preselected_yycj_proxy_form(client, db, monkeypatch):
    from app.modules.core import routes as core_routes

    group = _group(db)
    user = GroupUser(group_id=group.id, tg_id=734567, profile_data='{}', member_tags='[]')
    db.session.add(user)
    db.session.commit()
    _login(client)
    monkeypatch.setattr(
        core_routes,
        'global_ptb_app',
        SimpleNamespace(bot=SimpleNamespace(username='shanxiu_test_bot')),
    )

    page = client.get(f'/core/group/{group.id}/users')
    assert page.status_code == 200
    assert f'/core/group/{group.id}/yycj_admin?target_user_id={user.tg_id}' in page.get_data(as_text=True)

    response = client.get(
        f'/core/group/{group.id}/yycj_admin?target_user_id={user.tg_id}'
    )
    assert response.status_code == 302
    assert response.location == 'https://t.me/shanxiu_test_bot?start=yycj_admin_734567'
    assert client.get(
        f'/core/group/{group.id}/yycj_admin?target_user_id=999999'
    ).status_code == 404


def test_publish_create_only_does_not_overwrite_existing_certified_user(client, db):
    group = _group(db)
    user = GroupUser(
        group_id=group.id,
        tg_id=734567,
        profile_data='{"name":"Keep me"}',
        member_tags='["VIP"]',
    )
    db.session.add(user)
    db.session.commit()
    _login(client)

    response = client.post('/core/api/save_user', json={
        'group_id': group.id,
        'tg_id': user.tg_id,
        'profile': {'name': 'Overwrite attempt'},
        'member_tags': 'other',
        'create_only': True,
    })

    assert response.status_code == 200
    assert response.get_json()['status'] == 'exists'
    stored = GroupUser.query.filter_by(group_id=group.id, tg_id=user.tg_id).one()
    assert stored.profile_data == '{"name":"Keep me"}'
    assert stored.member_tags == '["VIP"]'
