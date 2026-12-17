"""Service and virtual queue cost model. Times in milliseconds."""
import time


def workload_cost(task):
    spec = task['payload']['workload']
    if 'input' in spec:
        kib = max(1, task.get('payload_bytes', 0) / 1024)
        # Tiny logs have a high fixed parsing cost. Do not extrapolate it to large shards.
        if spec['kind'] == 'log_analysis':
            return 'log_analysis:files:' + ('small' if kib <= 16 else 'large'), kib
        return spec['kind'] + ':files', kib
    return spec['kind'], spec['units']


def cost_key(task, node):
    name = workload_cost(task)[0] if task['payload'].get('workload') else 'text'
    return name + ':' + str(node.get('capacity',1))

def cost_profile(task, node):
    cost = service_ms(task,node)
    stats = node.get('cost_stats',{}).get(cost_key(task,node),{})
    deviation = stats.get('relative_error',.35)
    return {'service_ms':round(cost,2),'conservative_ms':round(cost*(1+2*deviation),2),
            'samples':stats.get('samples',0),'capacity':node.get('capacity',1)}

def text_units(payload):
    return max(1.0, sum(len(x) for x in payload['events']) / 32)


def components(task, node):
    payload = task["payload"]
    compute = (node.get('text_ms_per_unit', .2) * text_units(payload)
               + node.get('hash_ms_per_unit', 25) * payload.get('compute_loops', 0) / 20000)
    if 'capacity' not in node and 'text_ms_per_unit' not in node:
        # Preserve the original interface for external simulation profiles.
        units = max(1, len(payload['events'])) + payload.get('compute_loops', 0) / 20000
        compute = max(1.0, node.get('ms_per_unit', 20) * units)
    if payload.get('workload'):
        spec=payload['workload']
        name, units = workload_cost(task)
        defaults = ({'log_analysis':.2,'document_search':.4,'archive':1.2} if 'input' in spec
                    else {'log_analysis':.02,'document_search':.4,'archive':.08})
        compute = node.get('business_ms_per_unit',{}).get(name,defaults[spec['kind']]) * units
    resources = node.get('resources', {})
    if time.time() - (node.get('resources_at') or 0) < 15:
        cpu = resources.get('cpu_percent', 0)
        total, available = resources.get('memory_total_gib', 0), resources.get('memory_available_gib', 0)
        pressure = max(0, cpu - 85) / 100
        if total and available / total < .1: pressure += .5
        compute *= 1 + pressure
    transfer = task.get("payload_bytes", 0) * 8 / max(0.1, node.get("bandwidth_mbps", 100)) / 1000
    overhead = max(node.get('overhead_ms', 0), node.get('rtt_ms', 1))
    return compute * 1.15, transfer, overhead


def service_ms(task, node):
    return max(1.0, sum(components(task, node)))


def estimate_ms(task, node, now):
    ready = min(node['_slots']) if node.get('_slots') else node.get('busy_until', now)
    return max(0.0, ready - now) * 1000 + service_ms(task, node)


def reserve(task, node, now):
    """Reserve a virtual slot for each earlier queued task, without leasing it."""
    node["_reserved"] = node.get("_reserved", 0) + 1
    index = min(range(len(node['_slots'])), key=node['_slots'].__getitem__)
    node['_slots'][index] = max(now, node['_slots'][index]) + service_ms(task, node) / 1000
