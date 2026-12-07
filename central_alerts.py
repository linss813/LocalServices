"""Evaluate all registered nodes in the console, independently of browser tabs."""
from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time

from mailer import Mailer
from monitor import Alerts
from storage import read, write


class CentralAlerts:
    def __init__(self, nodes, interval):
        self.nodes = nodes
        self.interval = interval
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.rules = Alerts()
        self.watch = read('central-watch.json', {})
        self.engines = {}
        self.last_sample = {}
        self.failures = {}
        self.mailer = Mailer({'id': 'console', 'name': '统一告警中心'})

    def engine(self, ident):
        if ident not in self.engines:
            self.engines[ident] = Alerts('central-events-' + ident + '.json')
        return self.engines[ident]

    def start(self):
        self.mailer.start()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            while not self.stop.is_set():
                try:
                    list(pool.map(self.poll, self.nodes.list()))
                except Exception:
                    logging.exception('Central alert polling failed')
                self.stop.wait(self.interval)

    def poll(self, node):
        ident = node['id']
        try:
            snapshot = self.nodes.status(ident)
            sample = snapshot['sampledAt']
            max_age = max(60, 3 * snapshot.get('monitor', {}).get('sampleInterval', 10))
            if snapshot.get('error') or time.time() - sample > max_age:
                raise ValueError('采样已过期')
            with self.lock:
                engine = self.engine(ident)
                self.failures.pop(ident, None)
                if self.last_sample.get(ident) == sample:
                    return
                if ident not in self.watch:
                    self.watch[ident] = snapshot.get('rules', {}).get('watched', [])
                    write('central-watch.json', self.watch)
                engine.rules = dict(self.rules.rules, watched=self.watch.get(ident, []))
                events = engine.evaluate(snapshot, node=snapshot['node'])
                self.last_sample[ident] = sample
                self.mailer.enqueue_events(events)
        except Exception:
            with self.lock:
                self.failures[ident] = node['name']
                engine = self.engine(ident)
                engine.pending.clear()
                engine.recovery.clear()

    def events(self):
        return sorted(
            (e for node in self.nodes.list() for e in self.engine(node['id']).events),
            key=lambda e: e['time'], reverse=True)

    def decorate(self, status, ident):
        with self.lock:
            return dict(status, alerts=self.events(), centralAlerts=True,
                        alertUnavailable=list(self.failures.values()),
                        rules=dict(self.rules.rules, watched=self.watch.get(ident, [])),
                        email=self.mailer.public())

    def operate(self, ident, path, body):
        with self.lock:
            if path == 'rules':
                self.rules.configure(dict(body, watched=[]))
                for engine in self.engines.values():
                    engine.pending.clear()
                    engine.recovery.clear()
            elif path == 'ack':
                for node in self.nodes.list():
                    engine = self.engine(node['id'])
                    if any(e['id'] == body.get('id') for e in engine.events):
                        engine.acknowledge(body['id'])
                        break
                else:
                    raise ValueError('告警不存在')
            elif path == 'watch':
                snapshot = self.nodes.status(ident)
                target = body.get('id')
                if not isinstance(body.get('enabled'), bool) or not any(
                    s['id'] == target and s['kind'] not in ('process', 'socket')
                    for s in snapshot['services']
                ):
                    raise ValueError('无效服务或告警状态')
                watched = set(self.watch.get(ident, []))
                if body['enabled']:
                    watched.add(target)
                else:
                    watched.discard(target)
                self.watch[ident] = sorted(watched)
                write('central-watch.json', self.watch)
            elif path == 'email-test':
                self.mailer.test()
            return {'ok': True}
