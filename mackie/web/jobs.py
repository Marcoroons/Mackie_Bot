"""Slow work (backtests that download data, chats where Claude runs several tests) runs in the background.
The website starts a job, then asks every second how it's going."""
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor

KEEP_SECONDS = 3600


class Jobs:
    def __init__(self, workers=2):
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.jobs, self.lock = {}, threading.Lock()

    def start(self, fn, label=""):
        """Run fn(event) in the background, where event(kind, text) adds a progress line. Returns the job id."""
        job_id = uuid.uuid4().hex[:12]
        job = {"id": job_id, "label": label, "status": "running", "events": [], "result": None, "error": None,
               "started": time.time()}
        with self.lock:
            self._forget_old()
            self.jobs[job_id] = job

        def event(kind, text):
            job["events"].append({"kind": kind, "text": text, "t": round(time.time() - job["started"], 1)})

        def work():
            try:
                job["result"] = fn(event)
                job["status"] = "done"
            except Exception as e:
                print(traceback.format_exc(limit=5))
                job["error"], job["status"] = f"{type(e).__name__}: {e}", "failed"

        self.pool.submit(work)
        return job_id

    def get(self, job_id):
        return self.jobs.get(job_id)

    def _forget_old(self):
        cutoff = time.time() - KEEP_SECONDS
        for k in [k for k, j in self.jobs.items() if j["status"] != "running" and j["started"] < cutoff]:
            del self.jobs[k]
