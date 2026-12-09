import concurrent
import threading
from time import sleep
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
lock = threading.Lock()
# 定义一个函数，需要使用多线程处理


def task(threadname,num):
    calcu = 0
    for i in range(num):
        calcu += i

    current_time = time.strftime('%H:%M:%S', time.localtime())
    return {
        "name":threadname,
        "time":current_time,
        "total":calcu,
    }


# 创建包含四个线程的线程池(执行器)
executor = concurrent.futures.ThreadPoolExecutor(max_workers=4)

# 提交四个任务给执行器
futures = [executor.submit(task,f"thread{i}",i) for i in range(5,9)]

# as_completed：哪个任务先完成，就先返回哪个future，不按提交顺序
for fut in as_completed(futures):
    print(fut.result())

