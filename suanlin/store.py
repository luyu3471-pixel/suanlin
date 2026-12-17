import base64
import csv
import copy
import io
import json
import random
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from . import __version__, practical
from .resources import sanitize
from .business import validate as validate_workload, KINDS
from .scheduler import choose, estimate_ms, reserve, service_ms, text_units, POLICIES, eligible
from .scheduler import cost_key, node_block_reason, workload_cost
from .planning import queue_key
from .leases import LeaseManager, LEASE_SECONDS, MAX_ATTEMPTS
from .decisions import begin_attempt, close_attempt, recent_activity, needs_model, preview

OFFLINE_SECONDS = 10


class InputError(ValueError):
    pass

def number(value, name, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value <= maximum:
        raise InputError(f"{name} 必须在 {minimum} 到 {maximum} 之间")
    return value

class Store(LeaseManager):
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.db = sqlite3.connect(self.directory / "suanlin.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workers(id TEXT PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, kind TEXT, message TEXT);
        """)
        self.tasks = {r["id"]: json.loads(r["body"]) for r in self.db.execute("SELECT * FROM tasks")}
        self.shards = {}
        for task in self.tasks.values():
            part = (task['payload'].get('workload') or {}).get('shard')
            if part:
                self.shards[part['job'], part['index']] = task['id']
        self.workers = {r["id"]: json.loads(r["body"]) for r in self.db.execute("SELECT * FROM workers")}
        self.turn = 0
        self.plan_revision = max((t.get('scheduler_decision',{}).get('plan_revision',0) for t in self.tasks.values()),default=0)
        self.rng = random.Random(2030)
        # Running work cannot retain leases across a coordinator restart.
        for n in self.workers.values():
            # Re-register after restart so upgraded workers refresh capabilities.
            n.update(last_seen=0, busy_task=None, busy_until=0, active_tasks={}, session=secrets.token_urlsafe(24))
            self.save("workers", n)
        for t in self.tasks.values():
            if t['status'] in ('queued','running'):
                t.pop('scheduler_decision',None)
            if t["status"] == "running":
                close_attempt(t, "restart", time.time())
                exhausted = t["attempts"] >= MAX_ATTEMPTS
                t.update(status="failed" if exhausted else "queued", lease=None, worker_id=None,
                         finished_at=time.time() if exhausted else None,
                         error="协调器重启，重试次数已耗尽" if exhausted else None)
                self.save("tasks", t)
        token_file = self.directory / "access_token"
        if not token_file.exists():
            token_file.write_text(secrets.token_urlsafe(32), encoding="utf-8")
        self.token = token_file.read_text(encoding="utf-8").strip()
        self.ai = None
        if os.environ.get('SUANLIN_AI_SCHEDULER') == '1':
            from .ai_scheduler import AIScheduler
            self.ai = AIScheduler(self)
            self.ai.start()

    def save(self, table, item):
        self.db.execute(f"INSERT OR REPLACE INTO {table}(id,body) VALUES(?,?)", (item["id"], json.dumps(item, ensure_ascii=False)))
        self.db.commit()

    def event(self, kind, message):
        self.db.execute("INSERT INTO events(at,kind,message) VALUES(?,?,?)", (time.time(), kind, message))
        self.db.commit()

    def commit_plan(self, decisions, versions, expected_revision):
        with self.lock:
            if self.plan_revision != expected_revision:
                raise InputError('Plan changed during inference')
            updates = {}
            for task_id, decision in decisions.items():
                task = self.tasks[task_id]
                if task['status']!='queued' or task.get('revision',0)!=versions[task_id]:
                    raise InputError('Task changed during inference')
                updated = copy.deepcopy(task)
                old = updated.get('scheduler_decision')
                if old:
                    updated['plan_history'] = (updated.get('plan_history',[])+[old])[-5:]
                    updated['replan_count'] = updated.get('replan_count',0)+1
                updated.update(scheduler_decision=decision,revision=task.get('revision',0)+1)
                updates[task_id] = updated
            with self.db:
                self.db.executemany('INSERT OR REPLACE INTO tasks(id,body) VALUES(?,?)',
                    [(k,json.dumps(v,ensure_ascii=False)) for k,v in updates.items()])
            self.tasks.update(updates)
            self.plan_revision += 1
            self.changed.notify_all()

    def submit(self, data):
        with self.lock:
            name = data.get("name", "办公巡检事件分类")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                raise InputError("任务名称长度应为 1 到 80 字")
            workload = validate_workload(data['workload']) if data.get('workload') is not None else None
            events = data.get("events", ["业务处理："+workload['kind']] if workload else None)
            if not isinstance(events, list) or not 1 <= len(events) <= 128 or any(not isinstance(x, str) or not x.strip() or len(x) > 2000 for x in events):
                raise InputError("请提交 1 到 128 条非空文本，每条不超过 2000 字")
            policy = data.get("policy", "ai" if self.ai else "smart")
            privacy = data.get("privacy", "local_only")
            if policy not in POLICIES or privacy not in ("local_only", "any"):
                raise InputError("无效的调度策略或数据范围")
            if workload and 'input' in workload and privacy != 'local_only':
                raise InputError('文件任务仅分配给可信执行电脑')
            part = (workload or {}).get('shard')
            if part:
                previous = self.shards.get((part['job'], part['index']))
                if previous:
                    existing = self.tasks[previous]
                    if existing['payload']['workload']['shard'] != part:
                        raise InputError('同一分片的元数据冲突')
                    return self.public_task(existing, True)
            if len(self.tasks) >= 20000:
                raise InputError("任务存储达到 20000 条上限，请使用新数据目录")
            loops = number(data.get("compute_loops", 0), "负载循环", 0, 2000000)
            if not isinstance(loops, int):
                raise InputError("负载循环应为整数")
            if workload and loops:
                raise InputError('Business workloads cannot include artificial CPU loops')
            deadline = number(data.get("deadline_ms", 5000), "时限毫秒", 100, 300000)
            fixed_worker = data.get("fixed_worker_id")
            if fixed_worker is not None and (not isinstance(fixed_worker, str) or fixed_worker not in self.workers):
                raise InputError("指定的固定节点不存在")
            now = time.time()
            payload = {"events": events, "compute_loops": loops}
            if workload: payload["workload"] = workload
            t = {"id": uuid.uuid4().hex[:12], "name": name.strip(), "created_at": now, "deadline_at": now + deadline / 1000,
                 "deadline_ms": deadline, "policy": policy, "privacy": privacy, "payload": payload,
                 "payload_bytes": len(json.dumps(payload, ensure_ascii=False).encode()), "status": "queued", "attempts": 0,
                 "worker_id": None, "lease": None, "result": None, "error": None, "fixed_worker_id": fixed_worker}
            self.tasks[t["id"]] = t
            if part:
                self.shards[part['job'], part['index']] = t['id']
            self.save("tasks", t)
            self.event("task", f"任务 {t['id']} 已入队，{POLICIES[policy]}")
            self.changed.notify_all()
            if self.ai: self.ai.wake.set()
            return self.public_task(t, True)

    def register(self, data, peer):
        with self.lock:
            node_id = data.get("id")
            if not isinstance(node_id, str) or not 1 <= len(node_id) <= 64 or not all(c.isalnum() or c in "-_" for c in node_id):
                raise InputError("无效的节点 ID")
            name = data.get("name", node_id)
            if not isinstance(name, str) or not 1 <= len(name) <= 80:
                raise InputError("节点名称长度应为 1 到 80 字")
            host = data.get("host", "unknown")
            if not isinstance(host, str) or len(host) > 120:
                raise InputError("无效的主机名称")
            previous = self.workers.get(node_id)
            capacity = number(data.get('capacity', 1), '并行进程数', 1, 32)
            if not isinstance(capacity, int):
                raise InputError('并行进程数应为整数')
            if previous and time.time() - previous["last_seen"] < OFFLINE_SECONDS:
                raise InputError("节点 ID 已在线，请为此进程设置不同的 --id")
            if len(self.workers) >= 64 and not previous:
                raise InputError("原型最多保存 64 个节点")
            n = {"id": node_id, "name": name, "host": host, "peer": peer, "last_seen": time.time(), "busy_task": None,
                 "capacity": capacity, "active_tasks": {},
                 "busy_until": 0, "ms_per_unit": number(data.get("ms_per_unit", 25), "初始单位耗时", 0.001, 100000),
                 "rtt_ms": 1.0, "bandwidth_mbps": number(data.get("bandwidth_mbps", 100), "带宽配置", 0.1, 10000),
                 "trusted": previous.get("trusted", peer in ("127.0.0.1", "::1")) if previous else peer in ("127.0.0.1", "::1"),
                 "draining": previous.get("draining", False) if previous else False, "completed": previous.get("completed", 0) if previous else 0,
                 "session": secrets.token_urlsafe(24), "mode": "same_host" if peer in ("127.0.0.1", "::1") else "remote_host"}
            kinds=data.get('workload_kinds',[])
            if not isinstance(kinds,list) or any(k not in KINDS for k in kinds): raise InputError('Invalid workload capability')
            n['workload_kinds']=sorted(set(kinds))
            n['file_workloads'] = data.get('file_workloads') is True
            n['log_shards'] = data.get('log_shards') is True
            if previous and previous.get('host') == host and previous.get('capacity', 1) == capacity:
                for key in ('business_ms_per_unit', 'text_ms_per_unit', 'hash_ms_per_unit', 'overhead_ms'):
                    if key in previous: n[key] = previous[key]
            n['resources'] = sanitize(data.get('resources'))
            n['resources_at'] = time.time() if n['resources'] else None
            self.workers[node_id] = n
            self.save("workers", n)
            self.event("node", f"节点 {name} 已连接（{'同机进程' if n['mode'] == 'same_host' else '远程终端'}）")
            self.changed.notify_all()
            return {"id": node_id, "session": n["session"], "heartbeat_seconds": 2, "lease_seconds": LEASE_SECONDS, "capacity": capacity, "protocol": 2}

    def worker(self, data):
        node_id = data.get("id", "")
        n = self.workers.get(node_id) if isinstance(node_id, str) else None
        session = data.get("session", "")
        if not n or not isinstance(session, str) or not secrets.compare_digest(n["session"], session):
            raise InputError("节点会话无效，请重新注册")
        return n

    def heartbeat(self, data):
        with self.lock:
            n = self.worker(data)
            n["rtt_ms"] = number(data.get("rtt_ms", 1), "HTTP 往返耗时", 0, 120000)
            n["last_seen"] = time.time()
            if 'resources' in data:
                clean = sanitize(data['resources'])
                sequence = data.get('resource_sequence')
                if clean and (sequence is None or sequence != n.get('resource_sequence')):
                    n['resources'] = clean
                    n['resources_at'] = time.time()
                    n['resource_sequence'] = sequence
            # A live worker renews its lease even for a slow inference.
            active = data.get('active_tasks', [{'id': data.get('active_task'), 'lease': data.get('lease')}])
            if not isinstance(active, list) or len(active) > 32 or any(not isinstance(x, dict) for x in active):
                raise InputError('无效的活跃任务列表')
            now = time.time()
            for item in active:
                t = self.tasks.get(item.get('id'))
                if t:
                    self.expire(t, now)
                if t and t['status'] == 'running' and t.get('worker_id') == n['id'] and item.get('lease') == t['lease']:
                    t['lease_until'] = now + LEASE_SECONDS
                    self.save('tasks', t)
            cancel = [{'id':item.get('id'),'lease':item.get('lease')} for item in active
                      if self.tasks.get(item.get('id'),{}).get('status')=='cancelled'
                      and self.tasks[item['id']].get('worker_id')==n['id']
                      and self.tasks[item['id']].get('lease')==item.get('lease')]
            for item in active:
                t = self.tasks.get(item.get('id'))
                progress = item.get('progress')
                if t and t['status']=='running' and t.get('worker_id')==n['id'] and item.get('lease')==t.get('lease') and isinstance(progress,dict):
                    done,total = progress.get('done'),progress.get('total')
                    if type(done) is int and type(total) is int and 0<=done<=total and total>0:
                        t['progress']={'done':done,'total':total,'stage':str(progress.get('stage',''))[:40],'at':time.time()}
                        for key in ('elapsed_ms','memory_mib'):
                            value=progress.get(key)
                            if isinstance(value,(int,float)) and not isinstance(value,bool) and 0<=value<=10**9:
                                t['progress'][key]=value
                        if progress.get('stage') in ('log_analysis','archive') and done>0:
                            elapsed=time.time()-t.get('started_at',time.time())
                            n['active_tasks'][t['id']]=time.time()+max(.25,elapsed*(total-done)/done)
            return {"ok": True, "draining": n["draining"], 'cancel_tasks':cancel}

    def poll(self, data):
        wait = number(data.get('wait_seconds', 0), '长轮询等待秒数', 0, 2)
        end = time.monotonic() + wait
        with self.changed:
            while True:
                result = self._poll(data)
                remaining = end - time.monotonic()
                if result['task'] or remaining <= 0:
                    return result
                self.changed.wait(min(.2, remaining))

    def candidates(self, now):
        candidates = [dict(x, online=now - x["last_seen"] < OFFLINE_SECONDS) for x in self.workers.values()]
        for candidate in candidates:
            active = candidate.get('active_tasks', {})
            candidate['_slots'] = [end if end > now else now + max(.25, self.tasks.get(task_id, {}).get('predicted_ms', 0) / 1000 * .15) for task_id, end in active.items()]
            candidate['_slots'] += [now] * max(0, candidate.get('capacity', 1) - len(active))
        return candidates

    def _poll(self, data):
        with self.lock:
            n = self.worker(data)
            now = time.time()
            n["last_seen"] = now
            self.recover(now)
            if n["draining"] or len(n.get('active_tasks', {})) >= n.get('capacity', 1):
                return {"task": None}
            candidates = self.candidates(now)
            queued = sorted((t for t in self.tasks.values() if t["status"] == "queued"), key=queue_key)
            for t in queued:
                # Persist the random/round-robin choice while waiting for that
                # worker. Polling frequency must not bias either baseline.
                desired_id = t.get("desired_worker")
                desired = next((x for x in candidates if x["id"] == desired_id and eligible(t,x)), None)
                if t['policy'] in ('ai', 'adaptive'):
                    decision = t.get('scheduler_decision')
                    adaptive = t['policy'] == 'adaptive'
                    wants_model = needs_model(t, candidates, self.ai.model_seconds if self.ai else 5, now)
                    decision_budget = self.ai.budget(t,candidates,now) if self.ai and wants_model and not decision else 0
                    if not decision and self.ai and now - t['created_at'] < decision_budget and t['deadline_at'] - now > .1:
                        self.ai.wake.set()
                        hint = choose(t, candidates, now, 'smart')
                        if hint: reserve(t, hint, now)
                        continue
                    if not decision:
                        decision = {'source': 'rules_fallback', 'reason': 'decision_wait_budget' if self.ai else 'model_disabled', 'at': now, 'model_ms': 0}
                        if adaptive and not wants_model:
                            decision.update(source='adaptive', reason='low_overhead')
                        if t.get('planning_started_at') and decision['reason'] == 'decision_wait_budget':
                            decision['model_ms'] = round((now - t['planning_started_at']) * 1000, 2)
                        t['scheduler_decision'] = decision
                    model_decision = decision['source'] in ('qwen', 'qwen_guarded') or bool(decision.get('plan_revision'))
                    desired = next((x for x in candidates if x['id']==decision.get('worker_id') and eligible(t,x) and (not decision.get('node_session') or decision['node_session']==x.get('session'))), None) if model_decision else None
                    if not desired:
                        if model_decision:
                            if self.ai and decision.get('plan_revision') and not adaptive:
                                t['revision']=t.get('revision',0)+1
                                t.pop('scheduler_decision',None)
                                t['created_plan_after']=now
                                self.ai.wake.set()
                                continue
                            decision.pop('plan_revision', None)
                            decision.pop('worker_id', None)
                            decision.update(source='rules_fallback', reason='node_no_longer_eligible')
                        desired = choose(t, candidates, now, 'adaptive' if adaptive else 'smart')
                    elif not decision.get('plan_revision') and len(desired.get('active_tasks', {})) >= desired.get('capacity', 1):
                        alternative = choose(t, candidates, now, 'smart')
                        if alternative and alternative['id'] != desired['id'] and len(alternative.get('active_tasks', {})) < alternative.get('capacity', 1):
                            expected = estimate_ms(t, desired, now)
                            if estimate_ms(t, alternative, now) + max(250, expected * .05) < expected:
                                decision.update(source='qwen_guarded', reason='busy_node_rebalanced', previous_worker_id=desired['id'], worker_id=alternative['id'])
                                if self.ai: self.ai.status['dispatch_repairs'] += 1
                                desired = alternative
                elif not desired or t["policy"] == "smart":
                    desired = choose(t, candidates, now, t["policy"], self.turn, self.rng)
                    if desired and t["policy"] in ("random", "round_robin"):
                        self.turn += 1
                        t["desired_worker"] = desired["id"]
                        self.save("tasks", t)
                if not desired or desired["id"] != n["id"]:
                    if desired:
                        reserve(t, desired, now)
                    continue
                predicted = service_ms(t, n)
                if t['policy'] in ('ai', 'adaptive'):
                    t['scheduler_decision']['wait_ms'] = round((now-t['created_at'])*1000, 2)
                    t['scheduler_decision']['selected_worker'] = n['id']
                t.update(status="running", started_at=now, worker_id=n["id"], lease=secrets.token_urlsafe(24),
                         lease_until=now + LEASE_SECONDS, attempts=t["attempts"] + 1, predicted_ms=predicted, error=None)
                t['revision']=t.get('revision',0)+1
                begin_attempt(t, candidates, n, now, self.tasks)
                n.setdefault('active_tasks', {})[t['id']] = now + predicted / 1000
                n.update(busy_task=next(iter(n['active_tasks'])), busy_until=min(n['active_tasks'].values()))
                self.save("tasks", t)
                self.save("workers", n)
                self.event("dispatch", f"任务 {t['id']} 分配至 {n['name']}")
                return {"task": {k: t[k] for k in ("id", "lease", "payload")}}
            return {"task": None}

    def complete(self, data):
        with self.lock:
            n = self.worker(data)
            n['last_seen'] = time.time()
            t = self.tasks.get(data.get("task_id"))
            if t:
                self.expire(t, n['last_seen'])
            if not t or not isinstance(data.get("lease"), str) or t.get("worker_id") != n["id"] or not secrets.compare_digest(t.get("lease") or "", data["lease"]):
                return {"accepted": False, "reason": "stale_lease"}
            if t["status"] == "cancelled":
                self.release(n, t['id'])
                return {"accepted": False, "reason": "cancelled"}
            if t["status"] != "running":
                return {"accepted": False, "reason": "already_finished"}
            result = data.get("result")
            error = data.get("error")
            if error:
                if not isinstance(error, str) or len(error) > 1000:
                    raise InputError("无效的错误消息")
                close_attempt(t, 'error', time.time())
                t.pop('scheduler_decision', None)
                t.pop('progress', None)
                t.update(status="queued" if t["attempts"] < MAX_ATTEMPTS else "failed", error=error,
                         lease=None, worker_id=None, desired_worker=None, finished_at=time.time() if t["attempts"] >= MAX_ATTEMPTS else None)
            else:
                if not isinstance(result, dict) or not isinstance(result.get("predictions"), list) or (not t["payload"].get("workload") and len(result["predictions"]) != len(t["payload"]["events"])):
                    raise InputError("推理结果不完整")
                spec = t['payload'].get('workload')
                if spec:
                    provided = 'input' in spec
                    expected = ({'kind':spec['kind'],'units':spec['units'],'input_digest':practical.input_digest(spec)}
                                if provided else spec)
                    if (result.get('workload') != expected or not isinstance(result.get('summary'),dict)
                            or result.get('model') != 'business-algorithms-v1'):
                        raise InputError("业务结果与任务不匹配")
                    if provided and spec['kind'] == 'archive':
                        self.archive_bytes(result)
                    if 'shard' in spec and result['summary'].get('shard') != spec['shard']:
                        raise InputError('分片标识不匹配')
                if not (spec and 'input' in spec and spec['kind'] == 'archive'):
                    result.pop('artifact_base64', None)
                compute_ms = number(result.get("compute_ms"), "计算耗时", 0, 3600000)
                stats=n.setdefault('cost_stats',{}).setdefault(cost_key(t,n),{'samples':0,'relative_error':.35})
                stats['samples']+=1
                stats['relative_error']=.7*stats['relative_error']+.3*min(3,abs(compute_ms-t.get('predicted_ms',compute_ms))/max(1,t.get('predicted_ms',compute_ms)))
                load_ms = number(result.get('load_ms', 0), '附加负载耗时', 0, 3600000)
                classify_ms = number(result.get('classification_ms', max(0, compute_ms - load_ms)), '分类耗时', 0, 3600000)
                if t['payload'].get('workload'):
                    name, units = workload_cost(t)
                    costs = n.setdefault('business_ms_per_unit',{})
                    measured = compute_ms / units
                    costs[name] = .5 * costs.get(name,measured) + .5 * measured
                else:
                    n['text_ms_per_unit'] = .65 * n.get('text_ms_per_unit', .2) + .35 * classify_ms / text_units(t['payload'])
                if t['payload'].get('compute_loops'):
                    n['hash_ms_per_unit'] = .65 * n.get('hash_ms_per_unit', 25) + .35 * load_ms / (t['payload']['compute_loops'] / 20000)
                overhead = max(0, (time.time() - t['started_at']) * 1000 - compute_ms)
                n['overhead_ms'] = .65 * n.get('overhead_ms', overhead) + .35 * overhead
                units = max(1, len(t["payload"]["events"])) + t["payload"].get("compute_loops", 0) / 20000
                n["ms_per_unit"] = max(0.001, n["ms_per_unit"] * .65 + compute_ms / units * .35)
                n["completed"] += 1
                now = time.time()
                close_attempt(t, "completed", now, compute_ms)
                t.update(status="completed", result=result, finished_at=now, latency_ms=round((now - t["created_at"]) * 1000, 3),
                         deadline_met=now <= t["deadline_at"], lease=None)
            self.release(n, t['id'])
            self.save("tasks", t)
            self.save("workers", n)
            self.event("complete", f"任务 {t['id']} {t['status']}")
            return {"accepted": True}

    def cancel(self, task_id):
        with self.lock:
            t = self.tasks.get(task_id)
            if not t:
                raise InputError("任务不存在")
            if t["status"] in ("queued", "running"):
                t['revision']=t.get('revision',0)+1
                t.update(status="cancelled", finished_at=time.time())
                close_attempt(t, "cancelled", t["finished_at"])
                self.save("tasks", t)
                self.event("cancel", f"任务 {task_id} 已取消")
            return self.public_task(t, True)

    def configure_worker(self, node_id, data):
        with self.lock:
            n = self.workers.get(node_id)
            if not n:
                raise InputError("节点不存在")
            for key in ("draining", "trusted"):
                if key in data:
                    if not isinstance(data[key], bool):
                        raise InputError(f"{key} 应为布尔值")
                    n[key] = data[key]
            if "bandwidth_mbps" in data:
                n["bandwidth_mbps"] = number(data["bandwidth_mbps"], "配置带宽", .1, 10000)
            self.save("workers", n)
            self.event("config", f"节点 {n['name']} 配置已更新")
            self.changed.notify_all()
            return {"ok": True}

    @staticmethod
    def public_task(t, detail=False):
        excluded = {"lease", "lease_until", "desired_worker"}
        if not detail:
            excluded.update(("payload", "result", "trace"))
        public = copy.deepcopy({k: v for k, v in t.items() if k not in excluded})
        if detail:
            spec = public.get('payload', {}).get('workload')
            if spec and 'input' in spec:
                spec['input_meta'] = practical.input_metadata(spec)
                del spec['input']
            if isinstance(public.get('result'),dict):
                public['result']['download_available'] = bool(public['result'].pop('artifact_base64', None))
        for d in [public.get('scheduler_decision',{})]+public.get('plan_history',[]):
            d.pop('node_session',None)
        return public

    def snapshot(self):
        with self.lock:
            now = time.time()
            self.recover(now)
            nodes = [{k: v for k, v in x.items() if k != "session"} | {"online": now - x["last_seen"] < OFFLINE_SECONDS} for x in self.workers.values()]
            tasks = sorted(self.tasks.values(), key=lambda x: x["created_at"], reverse=True)
            done = [t for t in tasks if t["status"] == "completed"]
            latencies = sorted(t["latency_ms"] for t in done)
            # The task table is capped at 200 rows. Keep live work and each node's
            # latest results available independently, without exposing payloads.
            topology_keys = ('id', 'name', 'status', 'worker_id', 'created_at',
                             'started_at', 'finished_at', 'latency_ms', 'progress')
            node_tasks = {n['id']: {'running': [], 'recent': []} for n in nodes}
            for task in tasks:
                bucket = node_tasks.get(task.get('worker_id'))
                if bucket is not None and task['status'] == 'running':
                    bucket['running'].append(copy.deepcopy({k: task[k] for k in topology_keys if k in task}))
            for task in sorted(done, key=lambda t: t.get('finished_at', 0), reverse=True):
                bucket = node_tasks.get(task.get('worker_id'))
                if bucket is not None and len(bucket['recent']) < 3:
                    bucket['recent'].append(copy.deepcopy({k: task[k] for k in topology_keys if k in task}))
            return {"server_time": now, "version": __version__, "capabilities": {"file_workloads": True}, "ai_scheduler": dict(self.ai.status) if self.ai else {"enabled": False}, "nodes": nodes, "tasks": [self.public_task(t) for t in tasks[:200]],
                    "activity": recent_activity(tasks),
                    "topology": {"node_tasks": node_tasks, "recent_limit": 3},
                    "counts": {s: sum(t["status"] == s for t in tasks) for s in ("queued", "running", "completed", "failed", "cancelled")},
                    "metrics": {"total": len(tasks), "completed": len(done), "deadline_rate": sum(t.get("deadline_met", False) for t in done) / len(tasks) if tasks else None,
                                "mean_ms": sum(latencies) / len(latencies) if latencies else None,
                                "p95_ms": latencies[max(0, __import__('math').ceil(len(latencies) * .95) - 1)] if latencies else None,
                                "payload_bytes": sum(t["payload_bytes"] * t["attempts"] for t in tasks)},
                    "events": [dict(r) for r in self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 30")],
                    "measurement": "application_loopback" if all(n["mode"] == "same_host" for n in nodes) else "mixed_hosts",
                    "policies": POLICIES}

    def dispatch_status(self, task):
        nodes = self.candidates(time.time())
        if task.get('fixed_worker_id') and task['policy'] == 'fixed':
            nodes = [node for node in nodes if node['id'] == task['fixed_worker_id']]
        reasons = [node_block_reason(task,node) for node in nodes]
        candidates = [node for node, reason in zip(nodes,reasons) if reason is None]
        free = sum(len(node.get('active_tasks',{})) < node.get('capacity',1) for node in candidates)
        if candidates:
            reason = ('busy' if not free else 'planning' if self.ai
                      and needs_model(task, candidates, self.ai.model_seconds, time.time())
                      and not task.get('scheduler_decision') else 'dispatch')
        else:
            reason = next((key for key in ('memory','unsupported','untrusted','paused') if key in reasons), 'offline')
        return {'reason':reason,'eligible':len(candidates),'free':free,'online':sum(node['online'] for node in nodes)}

    def task(self, task_id):
        with self.lock:
            t = self.tasks.get(task_id)
            if not t:
                raise InputError("任务不存在")
            public = self.public_task(t, True)
            if t['status'] == 'queued':
                public['dispatch'] = self.dispatch_status(t)
                now = time.time()
                public['dispatch']['candidates'] = preview(t, self.candidates(now), now)
            return public

    def task_trace(self, task_id):
        """Read diagnostics without copying the user's input or computed artifacts."""
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise InputError('任务不存在')
            view = {k: task.get(k) for k in ('id', 'status', 'policy', 'created_at', 'finished_at')}
            view['trace'] = copy.deepcopy(task.get('trace', []))
            if task['status'] == 'queued':
                now = time.time()
                view['dispatch'] = self.dispatch_status(task)
                view['dispatch']['candidates'] = preview(task, self.candidates(now), now)
            return view

    @staticmethod
    def archive_bytes(result):
        encoded = result.get('artifact_base64')
        if not isinstance(encoded,str) or len(encoded) > 560 * 1024:
            raise InputError("脱敏压缩包无效")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise InputError("脱敏压缩包编码无效") from exc
        if len(data) > 420 * 1024 or not data.startswith(b'PK\x03\x04'):
            raise InputError("脱敏压缩包无效")
        return data

    def task_archive(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            if not task or task['status'] != 'completed' or not (task.get('result') or {}).get('artifact_base64'):
                return None
            return self.archive_bytes(task['result'])

    def export_csv(self):
        with self.lock:
            output = io.StringIO()
            fields = ["id", "name", "policy", "privacy", "status", "worker_id", "created_at", "started_at", "finished_at", "deadline_ms", "latency_ms", "deadline_met", "attempts", "payload_bytes", "predicted_ms"]
            writer = csv.DictWriter(output, fields, extrasaction="ignore")
            writer.writeheader()
            for t in self.tasks.values():
                row = {k: t.get(k, "") for k in fields}
                # Guard CSV formula injection in user-authored cells.
                for k, v in row.items():
                    if isinstance(v, str) and v.startswith(("=", "+", "-", "@", "\t", "\r")):
                        row[k] = "'" + v
                writer.writerow(row)
            return "\ufeff" + output.getvalue()
