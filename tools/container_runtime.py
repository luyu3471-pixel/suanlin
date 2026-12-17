"""Entrypoints for the isolated Compose example, including its opt-in fault fixture."""
import argparse
import os
from pathlib import Path
import socket
import time

from suanlin import worker
from suanlin.log_job import Client
from suanlin.server import create_server

KEY = Path('/keys/access_token')
IDS = {'worker-a', 'worker-b'}


def serve():
    os.umask(0o077)
    with create_server('0.0.0.0', 8765, '/state') as server:
        # The workers only see the credential volume. Keep SQLite private.
        tmp = KEY.with_suffix('.new')
        tmp.write_text(server.store.token, encoding='utf8')
        tmp.replace(KEY)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['serve', 'probe', 'work', 'trust', 'hold'])
    action = parser.parse_args().action
    if action == 'serve':
        serve()
        return
    node = os.getenv('NODE_ID')
    address = socket.gethostbyname('coordinator') if node else '127.0.0.1'
    url = f'http://{address}:8765'
    token = KEY.read_text(encoding='utf8').strip()
    if action in ('work', 'hold'):
        if action == 'hold':
            execute = worker.execute

            def controlled_wait(*args):
                time.sleep(90)
                return execute(*args)

            worker.execute = controlled_wait
        worker.Worker(url, token, name=node, node_id=node).run()
        return
    client = Client(url, token)
    online = {n['id']: n for n in client.call('/api/status')['nodes'] if n['online']}
    if action == 'probe':
        if node not in online or online[node]['host'] != socket.gethostname():
            raise SystemExit(1)
        return
    if set(online) != IDS or any(n['peer'] not in socket.gethostbyname_ex(k)[2]
                                 for k, n in online.items()):
        raise SystemExit('Expected only the two Compose workers with matching addresses')
    for key in sorted(IDS):
        client.call('/api/nodes/' + key, {'trusted': True})
        print(key, 'trusted')


if __name__ == '__main__':
    main()
