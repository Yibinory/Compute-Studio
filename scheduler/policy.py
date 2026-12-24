from __future__ import annotations

import time
import math
from .workdirs import available

ACTIVE = {'staging', 'launching', 'running', 'suspended', 'canceling', 'syncing', 'sync_failed', 'lost'}


def dependencies_ready(task, tasks):
    index = {t['id']: t for t in tasks}
    for key in task.get('depends_on', []):
        dep = index.get(key)
        if not dep or dep['status'] != 'success' or not dep.get('synced_at'):
            return False
    return True


def dependency_reason(task, tasks):
    index={t['id']:t for t in tasks};pending=[]
    labels={'draft':'草稿未入队','queued':'待调度','waiting':'等待资源','blocked':'等待它的前序','paused':'暂停排队','staging':'准备输入','launching':'启动中','running':'运行中','suspended':'运行暂停','canceling':'正在中断','sync_failed':'回传失败，请重试回传','failed':'执行失败','canceled':'已中断','lost':'状态未知'}
    for key in task.get('depends_on',[]):
        dep=index.get(key)
        if dep and dep['status']=='success' and dep.get('synced_at'):continue
        if not dep:pending.append('前序不存在 '+key);continue
        title='#'+str(dep.get('seq','?'))+' '+dep['name'];status=dep['status']
        if status=='syncing':
            percent=dep.get('runtime_progress',{}).get('percent')
            detail='计算已结束，回传中'+(f' {max(0,min(100,int(percent)))}%' if isinstance(percent,(int,float)) and math.isfinite(percent) else '')
        elif dep.get('archived'):detail='前序已归档，需先恢复归档'
        elif status=='success':detail='等待本机回传确认'
        else:detail=labels.get(status,status)
        pending.append(title+'（'+detail+'）')
    return '等待前序：'+'；'.join(pending[:3])+('；另有 '+str(len(pending)-3)+' 个前序未就绪' if len(pending)>3 else '') if pending else ''


def _candidate_servers(task, servers):
    for server in servers:
        if not server.get('enabled') or server.get('paused') or not server.get('connected'):
            continue
        if task.get('server_ids') and server['id'] not in task['server_ids']:
            continue
        yield server


def gpu_wait_reason(task, servers, settings):
    candidates = list(_candidate_servers(task, servers))
    if len(candidates) == 1:
        server = candidates[0]
        sampled = server.get('snapshot', {}).get('sampled_at')
        limit = settings.get('stale_seconds', 30)
        age = time.time() - sampled if sampled else None
        if age is not None and age > limit:
            stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(sampled))
            name = server.get('name') or server['id']
            # Keep the age at first rejection so every tick needn't rewrite every waiting task.
            prefix = f'{name} 的 GPU 快照已过期，最近成功采样于 {stamp}，有效期 {limit} 秒'
            if (task.get('reason') or '').startswith(prefix):
                return task['reason']
            return f'{prefix}，首次发现过期时已过去 {age:.1f} 秒，等待重新采样'
    if task.get('disk_exclusions'):
        return '等待可用工作目录；可释放空间后重新排队或添加工作盘'
    return '等待符合显存、利用率、服务器范围和磁盘门槛的 GPU'


def choose(task, servers, tasks, settings):
    """Rank globally: idle first, measured TFLOPS, available memory, stable IDs."""
    if task.get('archived'):return None
    options = []
    now = time.time()
    for server in _candidate_servers(task, servers):
        snap = server.get('snapshot', {})
        if now - snap.get('sampled_at', 0) > settings.get('stale_seconds', 30):
            continue
        if not available(task,server):
            continue
        for gpu in snap.get('gpus', []):
            key = gpu.get('uuid') or str(gpu['index'])
            if key in server.get('blocked_gpus', []):
                continue
            if task.get('gpu_name') and task['gpu_name'].lower() not in gpu.get('name', '').lower():
                continue
            owned = [t for t in tasks if t['status'] in ACTIVE and t.get('gpu_uuid') == key and (gpu.get('uuid') or t.get('server_id') == server['id'])]
            # Conservative reservations account for races between dispatch and sampling.
            reserved = sum(max(t.get('memory_mb',0), settings.get('zero_memory_reservation_mb', 1024)) for t in owned)
            samples = server.get('history', {}).get(key, [])[-settings.get('history_samples', 6):] or [gpu]
            peak_mem = max(g.get('memory_used_mb', 0) for g in samples)
            peak_util = max(g.get('utilization_gpu', 0) for g in samples)
            free = max(0, min(gpu.get('memory_free_mb',0), gpu.get('memory_total_mb',0)-peak_mem)-reserved)
            idle = bool(gpu.get('is_idle')) and not owned and peak_util <= 10
            level = task.get('level', 'idle_only')
            if not idle and (level == 'idle_only' or (level == 'low_interference' and peak_util >= task.get('max_utilization',30))):
                continue
            if free < task.get('memory_mb', 0):
                continue
            score = server.get('benchmarks', {}).get(key, {}).get('tensor_tflops', 0) or gpu.get('performance_hint',0)
            options.append((not idle, -score, -free, server['id'], gpu['index'], server, gpu))
    options.sort(key=lambda o: o[:5])
    return (options[0][-2], options[0][-1]) if options else None
