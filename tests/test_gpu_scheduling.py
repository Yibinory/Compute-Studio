import threading
import time
from types import SimpleNamespace

from scheduler import policy
from scheduler.policy import gpu_wait_reason
from test_api import client, login


def busy_sample():
    return {
        'sampled_at': 123, 'work_free_gb': 72,
        'gpus': [{'index': 0, 'uuid': 'busy', 'name': 'Test GPU', 'is_idle': False,
                  'memory_total_mb': 24000, 'memory_used_mb': 6000,
                  'memory_free_mb': 18000, 'utilization_gpu': 99}],
    }


def test_large_queue_checks_only_relevant_tasks_and_reserves_once(engine, setup_project, monkeypatch):
    project, servers = setup_project
    server = servers[0]
    template = engine.create_task(project['id'], {
        'name': 'train', 'command': 'echo train', 'level': 'emergency',
        'memory_mb': 15000, 'server_ids': [server['id']],
    }, persist=False)
    history = [dict(template, id=f'h{i}', seq=i, status='success', synced_at=1, command='x'*2700)
               for i in range(2436)]
    blocked = [dict(template, id=f'b{i}', seq=2436+i, status='blocked', depends_on=['q0'])
               for i in range(125)]
    ready = [dict(template, id=f'q{i}', seq=2561+i, status='waiting') for i in range(10)]
    engine.store.put_many([('tasks', t) for t in history + blocked + ready])
    monkeypatch.setattr(engine, 'probe_server', lambda server: busy_sample())
    launches = []
    monkeypatch.setattr(engine, 'launch_reserved', lambda task, *args: launches.append(task['id']))

    def forbid_history(read):
        def checked(kind):
            assert kind != 'tasks', 'Queue processing must not decode the entire task history'
            return read(kind)
        return checked

    for method in ('all', 'summaries'):
        monkeypatch.setattr(engine.store, method, forbid_history(getattr(engine.store, method)))
    engine.tick()
    assert launches == ['q0']
    first = engine.store.get('tasks', 'q0')
    assert first['status'] == 'staging' and first['gpu_uuid'] == 'busy' and first['attempt_id']
    assert all(engine.store.get('tasks', t['id'])['status'] == 'waiting' for t in ready[1:])
    assert all('等待前序' in engine.store.get('tasks', t['id'])['reason'] for t in blocked)


def test_expired_sample_waits_then_monitor_wakes_dispatch_without_requeue(engine, setup_project, monkeypatch):
    project, servers = setup_project
    server = servers[0]
    sid = server['id']
    now = time.time()
    old = now - 47.4
    # Fix only the selection clock. The monitor still timestamps real completions.
    monkeypatch.setattr(policy, 'time', SimpleNamespace(time=lambda: now, localtime=time.localtime,
                                                       strftime=time.strftime))
    server.update(connected=True, snapshot={**busy_sample(), 'sampled_at': old})
    engine.store.put('servers', server)
    task = engine.create_task(project['id'], {
        'name': 'urgent', 'command': 'echo test', 'server_ids': [sid],
        'level': 'emergency', 'memory_mb': 15000,
    })
    engine.task_action(task['id'], 'queue')
    engine.background_runtime = True
    engine.last_cleanup = time.time()
    release_probe = threading.Event()
    release_launch = threading.Event()
    started = threading.Event()
    attempts = []

    def probe(server):
        if server['id'] == sid:
            assert release_probe.wait(5)
        return busy_sample()

    def launch_reserved(task, server, gpu):
        attempts.append(task['attempt_id'])
        started.set()
        release_launch.wait(5)

    monkeypatch.setattr(engine, 'probe_server', probe)
    monkeypatch.setattr(engine, 'launch_reserved', launch_reserved)
    try:
        engine.tick()
        engine.probe_pending[servers[1]['id']].result(3)
        waiting = engine.store.get('tasks', task['id'])
        assert waiting['status'] == 'waiting' and not waiting['attempt_id']
        stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(old))
        for detail in (server['name'], '快照已过期', '30 秒', stamp, '47.4 秒'):
            assert detail in waiting['reason']
        assert engine.store.get('servers', sid)['snapshot']['sampled_at'] == old

        # No tick between the end of the probe and publication.
        engine.wake_event.clear()
        release_probe.set()
        engine.probe_pending[sid].result(3)
        assert engine.wake_event.is_set()
        updated = engine.store.get('servers', sid)
        assert updated['snapshot']['remote_sampled_at'] == 123
        assert updated['snapshot']['sampled_at'] > old
        assert updated['history']['busy'] == busy_sample()['gpus']

        engine.tick()
        assert started.wait(3)
        engine.tick()
        staged = engine.store.get('tasks', task['id'])
        assert staged['status'] == 'staging' and attempts == [staged['attempt_id']]
        assert len(engine.store.get('servers', sid)['history']['busy']) == 1
    finally:
        release_probe.set()
        release_launch.set()


def test_old_monitor_sample_does_not_replace_newer_launch_sample(engine, setup_project, monkeypatch):
    _, servers = setup_project
    server = servers[0]
    current = {**busy_sample(), 'sampled_at': time.time()}
    engine.store.put('servers', {**server, 'connected': True, 'snapshot': current})
    monkeypatch.setattr(engine, 'poll_one', lambda s: (s['id'], busy_sample(), None))
    engine.tick()
    saved = engine.store.get('servers', server['id'])
    assert saved['snapshot'] == current and not saved.get('history')


def test_manual_connect_cannot_overwrite_newer_monitor_sample(client, monkeypatch):
    c, app = client
    headers = login(c, app)
    engine = app.extensions['engine']
    server = engine.save_server({'host': 'fake', 'username': 'tester', 'work_root': '/work', 'data_root': '/data'})
    sid = server['id']
    newer = {**busy_sample(), 'sampled_at': time.time()}

    def delayed_result(server):
        engine.store.put('servers', {**server, 'connected': True, 'snapshot': newer})
        return sid, busy_sample(), None

    monkeypatch.setattr(engine, 'poll_one', delayed_result)
    monkeypatch.setattr(engine, 'enqueue', lambda label, function: function())
    response = c.post('/api/servers/'+sid+'/action', headers=headers, json={'action': 'connect'})
    assert response.status_code == 200
    assert engine.store.get('servers', sid)['snapshot'] == newer


def test_wait_reason_does_not_blame_unrelated_stale_server():
    stale = {'id': 'old', 'enabled': True, 'connected': True, 'snapshot': {'sampled_at': 123}}
    fresh = {**stale, 'id': 'new', 'snapshot': {'sampled_at': time.time()}}
    assert '过期' not in gpu_wait_reason({}, [stale, fresh], {})
    assert '过期' not in gpu_wait_reason({'server_ids': ['new']}, [stale], {})
    assert '工作目录' in gpu_wait_reason({'disk_exclusions': {'/old': 'disk'}}, [fresh], {})
