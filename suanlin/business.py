"""Business workloads for uploaded inputs and reproducible benchmarks."""
from collections import Counter, defaultdict
import hashlib
import io
import json
import math
import random
import re
import time
import zlib
from . import practical

KINDS = ('log_analysis', 'document_search', 'archive')
LIMITS = {'log_analysis': (1000, 2000000), 'document_search': (100, 100000), 'archive': (1000, 500000)}
SEED_TEXTS = (
    '机房设备巡检发现电源温度偏高请检查散热风扇和线路',
    '消防通道巡查确认纸箱货物已经移走出口畅通',
    '办公室门禁授权记录需要核实陌生人员夜间访问',
    '网络链路延迟增加请求超时需要检查交换设备',
    '服务器磁盘空间告警应清理过期备份并检查数据库',
    '仓库烟感触发后现场发现配电柜冒烟需人工复核',
    '人员正常通行设备运行稳定例行维护结束',
    '视频监控设备断线请检查供电和摄像头连接',
)

def validate(spec):
    if not isinstance(spec, dict) or set(spec)-{'kind','units','seed','input','shard'}:
        raise ValueError('业务任务输入格式无效')
    kind=spec.get('kind'); units=spec.get('units'); seed=spec.get('seed',2030)
    if kind not in KINDS: raise ValueError('Unknown business workload')
    if 'shard' in spec and (kind != 'log_analysis' or 'input' not in spec):
        raise ValueError('仅支持文本日志分片')
    if 'input' in spec:
        source = practical.validate_input(kind, spec['input'])
        units = len(source['files']) if kind == 'document_search' else max(1, len(source['files'][0]['text'].splitlines()))
        normalized = {'kind':kind,'units':units,'input':source}
        if 'shard' in spec:
            part = spec['shard']
            file = source['files'][0]
            if (not isinstance(part, dict) or set(part) != {'job', 'index', 'line', 'sha256'}
                    or not isinstance(part['job'], str) or not re.fullmatch('[a-f0-9]{32}', part['job'])
                    or type(part['index']) is not int or not 0 <= part['index'] < 20000
                    or type(part['line']) is not int or part['line'] < 1
                    or file['name'] != 'part.log'
                    or hashlib.sha256(file['text'].encode()).hexdigest() != part['sha256']):
                raise ValueError('无效的日志分片或内容摘要')
            normalized['shard'] = part
        return normalized
    low,high=LIMITS[kind]
    if isinstance(units,bool) or not isinstance(units,int) or not low<=units<=high:
        raise ValueError(f'{kind} units must be {low}..{high}')
    if isinstance(seed,bool) or not isinstance(seed,int) or not 0<=seed<=2147483647:
        raise ValueError('seed must be a nonnegative 32-bit integer')
    return {'kind':kind,'units':units,'seed':seed}

def features(spec):
    kind, units = spec['kind'], spec['units']
    provided = 'input' in spec
    # Conservative budgeting, not a measured resident-set guarantee.
    return {'kind':kind,'units':units,'estimated_memory_mib':round(128+(units*.008 if kind=='document_search' else units*.0002),1),
            'cpu_only':True,'input_source':'provided_text' if provided else 'seeded_synthetic','streaming':kind=='archive'}

def generate_records(spec):
    rng=random.Random(spec['seed'])
    for i in range(spec['units']):
        yield {'timestamp':1700000000+i//20,'device':f'edge-{rng.randrange(512):03d}',
               'site':f'site-{rng.randrange(24):02d}','status':rng.choices([200,400,500],[90,7,3])[0],
               'latency_ms':round(rng.lognormvariate(4,.7),2),'user':f'user-{rng.randrange(30000):05d}',
               'message':SEED_TEXTS[rng.randrange(len(SEED_TEXTS))], 'ticket':f'{i:08d}-{rng.randrange(1000000):06d}'}

def log_analysis(spec, progress=None):
    devices=defaultdict(lambda: {'count':0,'errors':0,'latency':0.0})
    counts=Counter();latencies=[];alerts=Counter();bytes_in=0
    pattern=re.compile('超时|告警|冒烟|断线|温度偏高')
    for index, original in enumerate(generate_records(spec)):
        if progress and index%1000==0: progress('log_analysis',index,spec['units'])
        # Exercise actual JSONL parsing, validation, aggregation and exact quantile sorting.
        line=json.dumps(original,ensure_ascii=False);bytes_in+=len(line.encode())
        row=json.loads(line);device=devices[row['device']]
        device['count']+=1;device['errors']+=int(row['status']>=400);device['latency']+=row['latency_ms']
        counts[str(row['status'])]+=1;latencies.append(row['latency_ms'])
        alerts.update(pattern.findall(row['message']))
    latencies.sort()
    top=sorted(devices.items(),key=lambda p:(-p[1]['errors'],-p[1]['count'],p[0]))[:10]
    return {'records':spec['units'],'input_bytes':bytes_in,'status_counts':dict(counts),'alert_terms':dict(alerts),
            'p95_latency_ms':latencies[math.ceil(len(latencies)*.95)-1], 'top_error_devices':top}

def document_search(spec, progress=None):
    documents=[];df=Counter();rng=random.Random(spec['seed'])
    for i in range(spec['units']):
        if progress and i%100==0: progress('build_index',i,spec['units'])
        # Independent document records with authored text, tags and unique ticket numbers.
        text='。'.join(SEED_TEXTS[rng.randrange(8)] for _ in range(12)) + f' 工单{i} 站点{rng.randrange(512)}'
        terms=Counter(text[j:j+2] for j in range(len(text)-1))
        documents.append((terms,1+sum(terms.values())/200));df.update(terms.keys())
    rankings=[]
    queries=['配电柜冒烟','门禁夜间访问','网络请求超时','清理磁盘备份','消防出口畅通','检查摄像头供电','机房线路散热','巡查仓库设备']
    for query in queries:
        q=Counter(query[j:j+2] for j in range(len(query)-1));scored=[]
        for i,(doc,length_norm) in enumerate(documents):
            if progress and i%1000==0: progress('search',i,len(documents))
            score=sum(count*math.log(1+spec['units']/(1+df[t]))*doc.get(t,0)/length_norm for t,count in q.items())
            scored.append((round(score,6),i))
        scored.sort(key=lambda p:(-p[0],p[1]))
        rankings.append({'query':query,'top10':scored[:10]})
    return {'documents':len(documents),'vocabulary':len(df),'queries':len(queries),'rankings':rankings}

def archive(spec, progress=None):
    content = hashlib.sha256()
    compressor=zlib.compressobj(9);digest=hashlib.sha256();raw_bytes=compressed_bytes=0
    for index, row in enumerate(generate_records(spec)):
        if progress and index%1000==0: progress('archive',index,spec['units'])
        row['user']='user-redacted'
        raw=(json.dumps(row,ensure_ascii=False,sort_keys=True)+'\n').encode()
        content.update(raw)
        raw_bytes+=len(raw);block=compressor.compress(raw);compressed_bytes+=len(block);digest.update(block)
    block=compressor.flush();compressed_bytes+=len(block);digest.update(block)
    return {'records':spec['units'],'uncompressed_bytes':raw_bytes,'compressed_bytes':compressed_bytes,
            'content_sha256':content.hexdigest(),
            'compression_ratio':round(compressed_bytes/raw_bytes,6),'archive_sha256':digest.hexdigest(),
            'artifact_retained':False,'purpose':'redact + compress + integrity validation; benchmark discards archive bytes'}

def run(spec, progress=None):
    spec=validate(spec);start=time.perf_counter()
    kind, artifact = spec['kind'], None
    provided = 'input' in spec
    if provided:
        report = progress or (lambda stage, done, total: None)
        if kind == 'archive':
            summary, artifact = practical.redact(spec['input'], report)
        elif 'shard' in spec:
            summary = practical.analyze(spec['input'], report, partial=True)
            summary['shard'] = spec['shard']
        else:
            handler = practical.analyze if kind == 'log_analysis' else practical.search
            summary = handler(spec['input'], report)
        workload = {'kind':kind,'units':spec['units'],'input_digest':practical.input_digest(spec)}
    else:
        summary = {'log_analysis':log_analysis,'document_search':document_search,'archive':archive}[kind](spec,progress)
        workload = spec
    if progress: progress('complete',spec['units'],spec['units'])
    elapsed=round((time.perf_counter()-start)*1000,3)
    digest=hashlib.sha256(json.dumps(summary,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return {'predictions':[],'model':'business-algorithms-v1','workload':workload,'summary':summary,'digest':digest,
            'compute_ms':elapsed,'classification_ms':0,'load_ms':0,'load_loops':0,
            'input_source':'provided_text' if provided else 'seeded_synthetic; business algorithms actually executed',
            **({'artifact_base64':artifact} if artifact else {})}
