import asyncio
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
app = FastAPI()
subs = set()
CMD = ['ffmpeg','-fflags','nobuffer','-f','alsa','-i','plughw:2,0','-ac','1','-ar','22050','-b:a','40k','-af','volume=1','-flush_packets','1','-f','mp3','-']
async def capture():
    while True:
        proc = await asyncio.create_subprocess_exec(*CMD, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            while True:
                chunk = await proc.stdout.read(1024)
                if not chunk:
                    break
                for q in list(subs):
                    if q.full():
                        try:
                            q.get_nowait()
                        except Exception:
                            pass
                    try:
                        q.put_nowait(chunk)
                    except Exception:
                        pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass
        await asyncio.sleep(2)
@app.on_event('startup')
async def _s():
    asyncio.create_task(capture())
@app.get('/radio.mp3')
async def radio():
    q = asyncio.Queue(maxsize=6)
    subs.add(q)
    async def gen():
        try:
            while True:
                yield await q.get()
        finally:
            subs.discard(q)
    return StreamingResponse(gen(), media_type='audio/mpeg')
