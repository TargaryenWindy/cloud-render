import importlib.util
import os
import tempfile
import unittest
import io
import zipfile
from pathlib import Path

class AppTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parents[1])
        os.environ['RENDER_DATA'] = self.temp.name
        spec = importlib.util.spec_from_file_location('render_test_app', Path(__file__).parents[1] / 'app.py')
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.module.app.config['SERVER_NAME'] = 'render.example.test'
        self.client = self.module.app.test_client()

    def tearDown(self):
        self.temp.cleanup()
        os.environ.pop('RENDER_DATA', None)

    def login(self):
        r = self.client.post('/api/login', json={'password': self.module.config['password']})
        return {'X-CSRF-Token': r.json['csrf']}

    def test_local_access_keeps_remote_auth_and_csrf(self):
        from unittest.mock import patch
        with patch.object(self.module, 'blender_path', return_value='blender'):
            for host in ('http://localhost', 'http://127.0.0.1', 'http://[::1]'):
                response = self.client.get('/api/state', base_url=host)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json['local_access'])
            response = self.client.get('/api/state', base_url='http://localhost')
            token = response.json['csrf']
            self.assertEqual(self.client.post('/api/queue', base_url='http://localhost',
                                             json={'paused':True}).status_code, 403)
            self.assertEqual(self.client.post('/api/queue', base_url='http://localhost',
                json={'paused':True}, headers={'X-CSRF-Token':token}).status_code, 200)
            for headers in ({'CF-Connecting-IP':'8.8.8.8'}, {'X-Forwarded-For':'127.0.0.1'}):
                self.assertEqual(self.client.get('/api/state', base_url='http://localhost',
                                                 headers=headers).status_code, 401)
            self.assertEqual(self.client.get('/api/state', base_url='http://localhost',
                environ_overrides={'REMOTE_ADDR':'192.168.1.2'}).status_code, 200)
            self.assertEqual(self.client.get('/api/state', base_url='http://192.168.1.10',
                environ_overrides={'REMOTE_ADDR':'192.168.1.2'}).status_code, 200)
            self.assertEqual(self.client.get('/api/state', base_url='http://192.168.1.10',
                environ_overrides={'REMOTE_ADDR':'8.8.8.8'}).status_code, 401)
            self.assertEqual(self.client.get('/api/state').status_code, 401)

    def test_auth_and_csrf(self):
        self.assertEqual(self.client.get('/api/state').status_code, 401)
        self.assertEqual(self.client.post('/api/login', json={'password': 'wrong'}).status_code, 401)
        headers = self.login()
        self.assertEqual(self.client.post('/api/queue', json={'paused': True}).status_code, 403)
        self.client.post('/api/queue', json={'paused': True}, headers=headers)
        self.assertTrue(self.client.get('/api/state').json['paused'])

    def test_upload_queue_cancel_retry(self):
        headers = self.login()
        r = self.client.post('/api/uploads', json={'name': '<test>.blend', 'size': 12}, headers=headers)
        ident = r.json['id']
        self.assertEqual(self.client.post(f'/api/uploads/{ident}/finish', headers=headers).status_code, 400)
        self.assertEqual(self.client.put(f'/api/uploads/{ident}?offset=1', data=b'BLENDER12345', headers=headers).status_code, 409)
        self.assertEqual(self.client.put(f'/api/uploads/{ident}?offset=0', data=b'BLENDER12345', headers=headers).status_code, 200)
        self.assertEqual(self.client.post(f'/api/uploads/{ident}/finish', headers=headers).status_code, 200)
        self.assertEqual(self.client.get(f'/api/jobs/{ident}/video').status_code, 404)
        for action, status in [('cancel', 'stopped'), ('retry', 'queued')]:
            self.assertEqual(self.client.post(f'/api/jobs/{ident}/{action}', headers=headers).status_code, 200)
            self.assertEqual(self.client.get('/api/state').json['jobs'][0]['status'], status)
        self.assertTrue(self.module.STATE.exists())

    def test_pause_active_job_and_resume_queue(self):
        m = self.module
        headers = self.login()
        ident = 'c' * 32
        folder = Path(self.temp.name) / ident
        folder.mkdir()
        job = dict(id=ident, status='rendering', name='scene.blend')
        waiting = dict(id='d'*32, status='queued')
        hidden = dict(id='e'*32, status='stopped', hidden=True)
        m.state['jobs'] = [job, waiting, hidden]
        m.active_ids.add(ident)
        def queue(paused):
            return self.client.post('/api/queue', json={'paused': paused}, headers=headers)
        self.assertEqual(queue(True).status_code, 200)
        self.assertTrue((folder/'stop.request').exists())
        self.assertEqual(job['status'], 'stopping')
        self.assertEqual(queue(False).status_code, 409)
        job['status'] = 'stopped'
        m.active_ids.clear()
        (folder/'checkpoint.json').write_text('{}')
        self.assertEqual(self.client.get(f'/api/jobs/{ident}/video').status_code, 404)
        self.assertEqual(queue(False).status_code, 200)
        self.assertEqual([j['status'] for j in m.state['jobs']], ['queued', 'queued', 'stopped'])

    def test_parallel_jobs_pause_recovery_and_still(self):
        from unittest.mock import patch
        import threading
        import time
        import json
        m = self.module
        headers = self.login()
        jobs = [dict(id=c*32, name=c+'.blend', status='queued') for c in 'abc']
        m.state['jobs'] = jobs
        for job in jobs:
            (m.DATA/job['id']).mkdir()
        release = threading.Event()
        launched = threading.Barrier(3)
        class Blender:
            def __init__(self, args, **kwargs):
                self.folder = Path(args[-1])
            @property
            def stdout(self):
                launched.wait(5)
                release.wait(5)
                frame_dir = self.folder/'frames'
                frame_dir.mkdir()
                name = 'frame-000000000.png'
                (frame_dir/name).write_bytes(b'image')
                (self.folder/'checkpoint.json').write_text(json.dumps({'frames':[{'file':name}]}))
                yield b'CLOUD_FRAME:1:1:5 seconds=2.5\n'
            def wait(self):
                return 0
        def post(url, body):
            return self.client.post('/api/'+url,json=body,headers=headers)
        self.assertEqual(post('queue/parallel', {'limit':0}).status_code,400)
        self.assertEqual(post('queue/parallel', {'limit':2}).status_code,200)
        post('queue', {'paused':False})
        with patch.object(m,'blender_path',return_value='blender'), patch.object(m.recovery,'tool',return_value='tool'), patch.object(m.subprocess,'Popen',Blender):
            with m.lock:
                m.dispatch_jobs()
            launched.wait(5)
            post('queue/parallel', {'limit':1})
            self.assertEqual(self.client.get('/api/state').json['active_count'],2)
            post('queue', {'paused':True})
            self.assertTrue(all((m.DATA/j['id']/'stop.request').exists() for j in jobs[:2]))
            release.set()
            deadline=time.monotonic()+5
            while m.active_ids and time.monotonic()<deadline:
                time.sleep(.01)
        self.assertEqual([j['status'] for j in jobs],['stopped','stopped','queued'])
        self.assertEqual(jobs[0]['frame_seconds'],2.5)
        self.assertGreater(self.client.get('/api/state').json['queue_fps'],0)
        with self.client.get('/api/jobs/'+jobs[0]['id']+'/still') as response:
            self.assertEqual(response.data,b'image')
        self.assertEqual(m.state['queue_completions'],0)

    def test_zip_and_local_project_sources(self):
        import time
        headers = self.login()
        m = self.module
        def upload_zip(names):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf,'w') as bundle:
                for name in names:
                    bundle.writestr(name,b'cached asset')
            data = buf.getvalue()
            ident = self.client.post('/api/uploads', json={'name':'scene.zip','size':len(data)},headers=headers).json['id']
            url = '/api/uploads/'+ident
            self.client.put(url+'?offset=0', data=data,headers=headers)
            self.assertEqual(self.client.post(url+'/finish',headers=headers).status_code,202)
            for _ in range(200):
                status = self.client.get(url+'/status')
                if status.status_code != 200 or status.json['ready']:
                    return ident,status
                time.sleep(.01)
            self.fail('Import timed out')
        ident,status = upload_zip(['shot/water.blend','shot/cache/data/test.uni'])
        self.assertTrue(status.json['ready'])
        job = m.state['jobs'][0]
        project = m.DATA/ident/job['bundled_project']
        self.assertEqual((project.parent/'cache/data/test.uni').read_bytes(),b'cached asset')
        bad,status = upload_zip(['../bad.blend'])
        self.assertEqual(status.status_code,400)
        self.assertFalse((m.DATA/'bad.blend').exists())
        original = m.DATA/'local.blend'
        original.write_bytes(b'original project')
        resp = self.client.post('/api/local-projects',json={'path':str(original)},headers=headers)
        self.assertEqual(resp.status_code,200)
        local = m.state['jobs'][-1]
        self.assertEqual(Path(local['local_project']),original)
        self.client.post('/api/jobs/'+local['id']+'/delete',headers=headers)
        self.assertEqual(original.read_bytes(),b'original project')

    def test_agent_link(self):
        owner = self.login()
        agent = self.module.app.test_client()
        def issue():
            result = self.client.post('/api/agent-link', json={}, headers=owner)
            return {'Authorization':'Bearer '+result.json['token']}
        headers = issue()
        self.assertEqual(agent.get('/agent').status_code, 200)
        self.assertEqual(agent.get('/api/state',headers=headers).status_code,401)
        self.assertEqual(agent.post('/agent/uploads',json={}).status_code,401)
        ident = agent.post('/agent/uploads',json={'name':'a.blend','size':12},headers=headers).json['id']
        path = '/agent/uploads/'+ident
        self.assertEqual(agent.put(path+'?offset=0',data=b'BLENDER12345',headers=headers).json['offset'],12)
        self.assertEqual(agent.post(path+'/finish',json={},headers=headers).status_code,200)
        job = '/agent/jobs/'+ident
        self.assertEqual(agent.get(job,headers=headers).json['status'],'queued')
        self.assertEqual(agent.post('/agent/start',json={},headers=headers).status_code,200)
        self.module.state['jobs'][0]['status']='completed'
        (self.module.DATA/ident/'output.mp4').write_bytes(b'movie')
        with agent.get(job+'/video?download=1',headers=headers) as result:
            self.assertEqual(result.data,b'movie')
        other = issue()
        self.assertEqual(agent.get(job,headers=headers).status_code,401)
        self.assertEqual(agent.get(job,headers=other).status_code,404)
        self.client.post('/api/agent-link',json={'revoke':True},headers=owner)
        self.assertEqual(agent.post('/agent/start',headers=other).status_code,401)

    def test_video_range(self):
        self.login()
        ident = 'a' * 32
        folder = Path(self.temp.name) / ident
        folder.mkdir()
        (folder / 'output.mp4').write_bytes(b'0123456789')
        self.module.state['jobs'].append({'id': ident, 'status': 'completed', 'name': 'test.blend'})
        with self.client.get(f'/api/jobs/{ident}/video', headers={'Range': 'bytes=2-5'}) as r:
            self.assertEqual(r.status_code, 206)
            self.assertEqual(r.data, b'2345')

    def test_manual_start_reorder_clear(self):
        headers = self.login()
        self.assertTrue(self.client.get('/api/state').json['paused'])
        self.module.state['jobs'] = [{'id': str(i), 'status': status} for i, status in enumerate(['queued', 'completed', 'queued', 'rendering'])]
        self.assertEqual(self.client.post('/api/queue/order', json={'ids': ['2', '0']}, headers=headers).status_code, 200)
        self.assertEqual([j['id'] for j in self.module.state['jobs'] if j['status'] == 'queued'], ['2', '0'])
        self.assertEqual(self.client.post('/api/queue/order', json={'ids': ['0']}, headers=headers).status_code, 409)
        jobs = [dict(id=c*32, status=status) for c,status in zip('abcdef', ['completed','queued','rendering','stopped','failed','finalizing'])]
        self.module.state['jobs'] = jobs
        self.module.state['paused'] = False
        for job in jobs:
            folder = self.module.DATA/job['id']
            folder.mkdir()
            (folder/'project.blend').write_bytes(b'keep')
        self.client.post('/api/queue/clear', json={}, headers=headers)
        self.assertEqual([j['status'] for j in self.module.state['jobs']], ['queued','rendering','stopped','failed','finalizing'])
        self.assertFalse(self.module.state['paused'])
        self.assertFalse((self.module.DATA/('a'*32)).exists())
        for job in jobs[1:]:
            self.assertTrue((self.module.DATA/job['id']/'project.blend').exists())

    def test_remove_settings_and_bulk_download(self):
        headers = self.login()
        for char in ('a', 'b'):
            ident = char * 32
            folder = Path(self.temp.name) / ident
            folder.mkdir()
            (folder / 'output.mp4').write_bytes(b'video-' + char.encode())
            self.module.state['jobs'].append({'id': ident, 'status': 'completed', 'name': 'same.blend'})
        ident = 'a' * 32
        self.client.post(f'/api/jobs/{ident}/remove', json={}, headers=headers)
        self.assertEqual(len(self.client.get('/api/state').json['jobs']), 1)
        self.assertEqual(self.client.get('/api/download-all').status_code, 302)
        self.assertEqual(len(self.client.get('/api/downloads').json['files']), 2)
        self.client.post('/api/settings', json={'zip_threshold': 2}, headers=headers)
        with self.client.get('/api/download-all') as r:
            self.assertEqual(r.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(r.data)) as archive:
                self.assertEqual(len(archive.namelist()), 2)
                self.assertEqual(len(set(archive.namelist())), 2)
        ident = 'b' * 32
        folder = Path(self.temp.name) / ident
        (folder / 'checkpoint.json').write_text('{}')
        for invalid in ({'samples': -1}, {'fps': 'nan'}, {'resolution_x': 10.5}, {'engine': 'arbitrary'}):
            self.assertEqual(self.client.post(f'/api/jobs/{ident}/settings', json=invalid, headers=headers).status_code, 400)
        self.assertEqual(self.client.post(f'/api/jobs/{ident}/settings', json={'resolution_x': 640, 'samples': 32, 'fps': 23.976}, headers=headers).status_code, 200)
        self.assertFalse((folder / 'checkpoint.json').exists())
        self.assertEqual(self.module.state['jobs'][1]['status'], 'stopped')
        self.assertEqual(__import__('json').loads((folder/'settings.json').read_text())['fps'], 23.976)
        self.module.state['jobs'][1]['status'] = 'rendering'
        self.assertEqual(self.client.post(f'/api/jobs/{ident}/settings', json={}, headers=headers).status_code, 409)

    def test_zip_threshold(self):
        headers = self.login()
        self.assertEqual(self.client.get('/api/state').json['zip_threshold'], 10)
        for invalid in (0, -1, 1.5, 1001, None, True):
            self.assertEqual(self.client.post('/api/settings', json={'zip_threshold': invalid}, headers=headers).status_code, 400)
        self.assertEqual(self.client.post('/api/settings', json={'zip_threshold': 15, 'fps': 30}, headers=headers).status_code, 200)
        self.assertEqual(self.client.get('/api/state').json['zip_threshold'], 15)
        self.assertEqual(self.module.state['global_settings'], {'fps': 30})

    def test_global_priority_and_checkpoint_invalidation(self):
        headers = self.login()
        self.assertEqual(self.client.post('/api/settings', json={'fps': 0}, headers=headers).status_code, 400)
        self.assertEqual(self.client.post('/api/settings', json={'fps': 30, 'samples': 64}, headers=headers).status_code, 200)
        self.assertEqual(self.client.get('/api/state').json['global_settings'], {'fps': 30, 'samples': 64})
        ident = 'c' * 32
        folder = Path(self.temp.name) / ident
        folder.mkdir()
        job = {'id': ident, 'name': 'test.blend', 'status': 'stopped', 'settings': {'samples': 8}, 'frame': 10}
        self.module.state['jobs'].append(job)
        effective = self.module.prepare_settings(job, folder)
        self.assertEqual(effective, {'fps': 30, 'samples': 8})
        (folder / 'checkpoint.json').write_text('{}')
        # A masked global change must preserve this project's checkpoints.
        self.client.post('/api/settings', json={'fps': 30, 'samples': 128}, headers=headers)
        self.module.prepare_settings(job, folder)
        self.assertTrue((folder / 'checkpoint.json').exists())
        # An inherited change requires a new render.
        self.client.post('/api/settings', json={'fps': 60, 'samples': 128}, headers=headers)
        self.assertEqual(self.module.prepare_settings(job, folder), {'fps': 60, 'samples': 8})
        self.assertFalse((folder / 'checkpoint.json').exists())
        self.assertIsNone(job['frame'])
        # Clearing the project field returns it to global inheritance.
        self.client.post(f'/api/jobs/{ident}/settings', json={'samples': None}, headers=headers)
        self.assertEqual(self.module.effective_settings(job), {'fps': 60, 'samples': 128})
        self.client.post('/api/settings', json={}, headers=headers)
        self.assertEqual(self.module.effective_settings(job), {})

if __name__ == '__main__':
    unittest.main()
