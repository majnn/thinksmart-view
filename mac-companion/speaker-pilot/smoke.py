import asyncio, importlib.util, os, pathlib, threading
from http.server import HTTPServer
from types import SimpleNamespace
import numpy as np
base=pathlib.Path(__file__).resolve().parents[2]
root=pathlib.Path.home()/'Library/Application Support/ThinkSmart/SpeakerPilot'
def load(name, p):
 spec=importlib.util.spec_from_file_location(name,p)
 m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m
srv=load('srv',base/'mac-companion/speaker-pilot/serve.py')
pilot=srv.load_pilot()
os.environ['THINKSMART_SPEAKER_TOKEN']='a'*64 # dummy test credential only
hub=load('hub',base/'device/xiaozhi-hub/main/xiaozhi-server/core/utils/speaker_profile.py')
e,_=pilot.model()
fixtures=root/'fixtures'
def waveform(p):
 return (np.clip(pilot.audio(fixtures/p)[:48000],-0.9999,0.9999)*32768).astype('<i2').tobytes()
profiles={}
pilot.read_profiles=lambda:profiles
posts=[]
class Counted(srv.make_handler(pilot,e,'a'*64,lambda name: {'A':'brief','B':'gentle'}.get(name))):
 def do_POST(self):
  posts.append(1)
  super().do_POST()
async def main():
 c=SimpleNamespace()
 hub.offer(c,bytes(200000))
 assert len(hub.take(c))==hub.MAX and hub.take(c) is None
 hub.offer(c,bytes(1000)); assert hub.take(c) is None
 a=waveform('fangjun-test-sr-1.wav')
 b=waveform('liudehua-test-sr-1.wav')
 g=waveform('leijun-test-sr-1.wav')
 assert await hub.style_for(a) is None and not posts
 for name,prefix in [('A','fangjun'),('B','liudehua')]:
  profiles[name]=pilot.unit(np.mean([pilot.embed(e,pilot.audio(fixtures/f'{prefix}-sr-{i}.wav')) for i in (1,2)],axis=0))
 assert await hub.style_for(a)=='brief'
 assert await hub.style_for(b)=='gentle'
 assert await hub.style_for(g) is None
 assert await hub.style_for(bytes(64000)) is None
 assert await hub.style_for(a[:1000]) is None
 assert len(posts)==4
 v=[{'role':'system','content':'original'},{'role':'user','content':'question'}]
 styled=hub.decorate(v,'brief')
 assert styled!=v and v[0]['content']=='original' and hub.decorate(v,None)==v
 assert 'A' not in styled[0]['content']
 hub.TOKEN='0'*64
 assert await hub.style_for(a) is None
with HTTPServer(('127.0.0.1',0),Counted) as server:
 th=threading.Thread(target=server.serve_forever,daemon=True)
 th.start()
 hub.LOCAL='http://127.0.0.1:'+str(server.server_port)
 try: asyncio.run(main())
 finally: server.shutdown(); th.join()
async def offline():
 import time
 t=time.monotonic()
 assert await hub.style_for(bytes(64000)) is None
 assert time.monotonic()-t<.45
asyncio.run(offline())
print('PASS enrollment gate, 2 profiles distinct with public speech, guest, silence, short input, auth, bounded capture, nonpersistent prompt, and offline fallback')
