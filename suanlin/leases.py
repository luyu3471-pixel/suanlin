"""Coordinator lease transitions. The store owns locking and persistence."""
from .decisions import close_attempt

LEASE_SECONDS = 25
MAX_ATTEMPTS = 3


class LeaseManager:
    def recover(self, now):
        with self.lock:
            for task in self.tasks.values():
                self.expire(task, now)

    def expire(self, t, now):
        """Called under self.lock. The lease interval excludes its end."""
        if t['status'] not in ('cancelled', 'running') or now < t.get('lease_until', 0):
            return
        node = self.workers.get(t.get('worker_id'))
        if node and t['id'] in node['active_tasks']:
            self.release(node, t['id'])
        if t['status'] == 'cancelled':
            return
        close_attempt(t, 'expired', now)
        retry = t['attempts'] < MAX_ATTEMPTS
        t.pop('scheduler_decision', None)
        t.pop('progress', None)
        t.update(status="queued" if retry else "failed", lease=None, worker_id=None,
                 desired_worker=None, finished_at=None if retry else now,
                 error="节点租约到期，任务已重排" if retry else "重试次数已耗尽")
        self.save("tasks", t)
        self.event("recovery", f"任务 {t['id']} 租约到期，状态 {t['status']}")

    def release(self, node, task_id):
        node.setdefault('active_tasks', {}).pop(task_id, None)
        node['busy_task'] = next(iter(node['active_tasks']), None)
        node['busy_until'] = min(node['active_tasks'].values(), default=0)
        self.save('workers', node)
        with self.changed:
            self.changed.notify_all()
