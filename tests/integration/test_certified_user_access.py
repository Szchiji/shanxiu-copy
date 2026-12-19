from datetime import datetime, timedelta
from uuid import uuid4

from app.models import BotGroup, GroupUser


def _login(client, clone_id=None):
    with client.session_transaction() as sess:
        sess['logged_in'] = True
        if clone_id is not None:
            sess['clone_id'] = clone_id


def _groups(db):
    suffix = uuid4().int % 1000000
    own = BotGroup(chat_id=f'-1{suffix:06d}', title='own', type='supergroup', clone_id=1)
    other = BotGroup(chat_id=f'-2{suffix:06d}', title='other', type='supergroup', clone_id=2)
    db.session.add_all([own, other])
    db.session.flush()
    return own, other


def test_clone_admin_cannot_read_or_write_other_clone_users(client, db):
    own, other = _groups(db)
    user = GroupUser(
        group_id=other.id,
        tg_id=9988,
        profile_data='{"name":"secret"}',
    )
    db.session.add(user)
    db.session.commit()
    _login(client, clone_id=1)

    detail = client.get(
        f'/core/api/get_user_info?group_id={other.id}&user_id={user.id}'
    )
    member_detail = client.get(
        f'/core/api/get_member_detail?group_id={other.id}&user_id={user.tg_id}'
    )
    imported = client.post('/core/api/bulk_import_users', json={
        'group_id': other.id,
        'users': [{'tg_id': '7777', 'profile': {'name': 'injected'}}],
    })
    exported = client.post('/core/api/export_users', json={'group_id': other.id})

    assert detail.status_code == 403
    assert member_detail.status_code == 403
    assert imported.status_code == 403
    assert exported.status_code == 403
    assert GroupUser.query.filter_by(group_id=other.id, tg_id=7777).first() is None


def test_page_users_does_not_pollute_current_group_on_forbidden_request(client, db):
    own, other = _groups(db)
    _login(client, clone_id=1)

    response = client.get(f'/core/group/{other.id}/users')

    assert response.status_code == 403
    with client.session_transaction() as sess:
        assert sess.get('current_group_id') is None


def test_export_import_restores_expiration_and_banned_state(client, db):
    group = BotGroup(chat_id=f'-3{uuid4().int % 1000000:06d}', title='restore', type='supergroup', clone_id=None)
    db.session.add(group)
    db.session.flush()
    expiration = datetime.now() + timedelta(days=30)
    user = GroupUser(
        group_id=group.id,
        tg_id=12345,
        profile_data='{"name":"restore me"}',
        member_tags='["VIP"]',
        expiration_date=expiration,
        is_banned=True,
    )
    db.session.add(user)
    db.session.commit()
    _login(client)

    exported = client.post('/core/api/export_users', json={'group_id': group.id})
    assert exported.status_code == 200
    content = exported.get_json()['xlsx_content']

    db.session.delete(user)
    db.session.commit()

    imported = client.post('/core/api/bulk_import_users', json={
        'group_id': group.id,
        'xlsx_content': content,
    })
    assert imported.status_code == 200
    assert imported.get_json()['success_count'] == 1

    restored = GroupUser.query.filter_by(group_id=group.id, tg_id=12345).one()
    assert restored.expiration_date == expiration.replace(microsecond=0)
    assert restored.is_banned is True
    assert restored.member_tags == '["VIP"]'


def test_bulk_import_skips_duplicate_ids_in_same_payload(client, db):
    group = BotGroup(chat_id=f'-4{uuid4().int % 1000000:06d}', title='duplicates', type='supergroup', clone_id=None)
    db.session.add(group)
    db.session.commit()
    _login(client)

    response = client.post('/core/api/bulk_import_users', json={
        'group_id': group.id,
        'users': [
            {'tg_id': '4567', 'profile': {'name': 'first'}},
            {'tg_id': '4567', 'profile': {'name': 'duplicate'}},
        ],
    })

    assert response.status_code == 200
    assert response.get_json()['success_count'] == 1
    assert response.get_json()['skipped_count'] == 1
    assert GroupUser.query.filter_by(group_id=group.id, tg_id=4567).count() == 1
