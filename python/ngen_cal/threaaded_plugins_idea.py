from concurrent.futures import ThreadPoolExecutor, as_completed
import subprocess
import random

checkin_pool = ThreadPoolExecutor(1, thread_name_prefix="plugin_worker")


def call_plugin(s: str):
    checkin_pool.submit(print, s, flush=True).result()


def work(order: int, wait_time: float):
    checkin_msg = f"starting: {order}"
    call_plugin(checkin_msg)
    subprocess.check_call(["sleep", str(wait_time)])
    call_plugin(f"finished: {order}")


def main():
    pool = ThreadPoolExecutor(8, thread_name_prefix="agent_worker")
    jobs = []
    for i in range(12):
        wait_time = random.random()
        job = pool.submit(work, i, wait_time)
        jobs.append(job)
    for job in as_completed(jobs):
        ...
    pool.shutdown()
    checkin_pool.shutdown()


if __name__ == "__main__":
    main()
