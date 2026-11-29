"""Estimate remaining render time by scheduling remaining frame work into slots."""
import heapq
import statistics
import time


def estimate(jobs, parallel, paused, now=None):
    now = time.time() if now is None else now
    pending = [j for j in jobs if j['status'] in ('queued', 'rendering', 'stopping', 'encoding', 'finalizing')
               or (j['status'] == 'stopped' and not j.get('hidden'))]
    if not pending:
        return dict(seconds=0, assumed_projects=0)
    running = [j for j in pending if j['status'] in ('rendering', 'stopping')]
    reference = running or [j for j in pending if j['status'] == 'stopped']
    measured = [statistics.mean(j['recent_frame_times']) for j in reference if j.get('recent_frame_times')]
    if not measured:
        return dict(seconds=None, assumed_projects=0)
    typical_seconds = statistics.median(measured)
    def length(job):
        if job.get('start') is None or job.get('end') is None:
            return None
        return max(0, (job['end'] - job['start']) // max(1, job.get('step', 1)) + 1)
    lengths = [length(j) for j in reference if length(j) is not None]
    typical_length = round(statistics.median(lengths)) if lengths else None
    slots = []
    waiting = []
    assumed = 0
    for job in pending:
        if job['status'] in ('encoding', 'finalizing'):
            slots.append(0)
            continue
        total = length(job)
        if total is None:
            total = typical_length
            assumed += 1
        if total is None:
            return dict(seconds=None, assumed_projects=assumed)
        step = max(1, job.get('step', 1))
        done = max(0, (job['frame'] - job.get('start', 1)) // step + 1) if job.get('frame') is not None else 0
        seconds_per_frame = (statistics.mean(job['recent_frame_times']) if job.get('recent_frame_times') else typical_seconds) if job in reference else typical_seconds
        duration = max(0, total-done) * seconds_per_frame
        active = job['status'] in ('rendering', 'stopping')
        if active and not paused and job.get('frame_finished_at'):
            duration = max(0, duration - min(now-job['frame_finished_at'], seconds_per_frame))
        if active:
            slots.append(duration)
        else:
            waiting.append(duration)
    # Lowering the limit does not interrupt existing workers.
    slots.sort(reverse=True)
    slots = slots[:parallel]
    slots.extend([0] * (parallel-len(slots)))
    heapq.heapify(slots)
    for duration in waiting:
        heapq.heapreplace(slots, slots[0]+duration)
    return dict(seconds=max(slots), assumed_projects=assumed)
