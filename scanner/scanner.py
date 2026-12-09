import httpx
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib, random,re,string
from scanner.config import ScanConfig
from scanner.proxy_pool import ProxyPool
MAX_ERROR_STREAK = 20  # 连续这么多条请求失败，就认为目标不可达（或代理全挂了），提前中止

# -----------------------------------字典读取函数开始---------------------------------------------
def load_wordlist(path: str) -> list:
    """读字典：跳过注释和空行，顺手去重。"""
    words, seen = [], set()
    with open(path, encoding="utf-8") as f:
        for line in f:                      # 逐行读，不一次性读入内存
            word = line.strip().lstrip("/")  # 去掉左边的斜杠，在查重可以去除a和/a重复
            if not word or word.startswith("#"):
                continue
            if word not in seen:
                seen.add(word)
                words.append(word)
    return words
# 这里去重为什么不直接if not in words,为什么还要加个seen?
# seen=set() 这是集合，集合底层哈希表，**自动去重、无序、不能下标访问、查找快**
# 他查找的时候是算一个hash值然后搜索锁定，而列表查找是按顺序一个一个比对
# 所以字典量大的话，会快很多
# -----------------------------------字典读取函数结束---------------------------------------------




# -----------------------------------路径规范函数开始------------------------------------------
def normalize_base_url(url: str) -> str:
    """补全协议头、去掉末尾斜杠：127.0.0.1:6236/ -> http://127.0.0.1:6236"""
    url = url.strip().lstrip("/")
    if "://" not in url:
        url = "http://" + url
    return url.rstrip("/")
# -----------------------------------路径规范函数结束---------------------------------------------





# -----------------------------------路径拼接函数开始---------------------------------------------
def join_url(base_url:str,path_in_words:str) -> str:
        return base_url.rstrip("/") + "/" + path_in_words.lstrip("/")
# -----------------------------------路径拼接函数结束---------------------------------------------

# random_path 和 fingerprint 以及下面scan里边的基线探测是为了去误报
def random_path() -> str:
    # 生成一个几乎不可能存在的路径
    # 随机生成16个小写字符，然后拼接成字符串
    return "".join(random.choices(string.ascii_lowercase,k=16))


def fingerprint(body: str) -> str:
    """响应指纹：把正文里的数字全部抹掉再算哈希。
    时间戳、随机数、request-id 这些数字每次请求都不一样，不抹掉的话同一个页面每次的指纹都不同"""
    # \d+ 是正则匹配连续数字 替换为空
    text = re.sub(r"\d+", "", body)

    # `text.encode("utf-8", "replace")`把删完数字后的字符串转成 bytes；`replace` 遇到无法 utf-8 解码的乱码字符，用替换字符，避免直接抛异常。
    # `hashlib.md5(...).hexdigest()`对清理后的文本做 MD5 哈希，返回 32 位十六进制字符串（就是指纹）。
    return hashlib.md5(text.encode("utf-8", "replace")).hexdigest()


# 循环扫描 加线程池以及限速器
class RateLimiter:
    # 全局限速：所有线程合计不超过rate次/秒（rate<=0表示不限）
    def __init__(self, rate:float):
        self.min_interval = 1.0/rate if rate > 0 else 0.0
        # 上一次放行请求的时间戳
        self._last = 0.0
        # 创建互斥锁：多线程竞争修改 _last 的时候，防止并发错乱
        self._lock = threading.Lock()

    def wait(self):
        """线程调用这个方法，控制全局请求频率，没到时间就sleep等待"""
        # 间隔<=0代表不限速，直接放行
        if self.min_interval <= 0:
            return
        # 间隔大于零就等
        # 加锁，保证同一时间只有一个线程修改_last
        with self._lock:
            now = time.perf_counter()  # 单调时钟，不受系统时间修改影响，适合计时
            target = max(now, self._last + self.min_interval)  # 目标放行时间：上一次放行时间 + 最小间隔；不能小于当前时间
            # 更新上次放行时间为本次目标时间
            self._last = target
        # 计算需要休眠多久
        delay = target-now
        if delay > 0:
            time.sleep(delay)
def scan(cfg:ScanConfig):
    # cfg 是一个拼好的配置对象：命令行、配置文件、以后的 MCP 都是先拼好这一个对象再传进来，
    # scan 不用关心每个参数是从哪来的
    base_url = normalize_base_url(cfg.url)
    words = load_wordlist(cfg.dict_path)
    status_whitelist= cfg.status_codes
    total = len(words)
    yield {"type": "start", "total": total,"url": base_url,"proxies": len(cfg.proxies)}
    # 第一个yield解释：
    # 调用 `scan(...)` 的时候：**代码不会立刻跑里面循环**，只是创建一个生成器对象。
    # 执行到这一行 `yield {"type": "start"...}`，**把这个字典抛出去，然后暂停在这里**。
    # 👉 作用：对外通知「扫描开始了，一共有多少条字典」，给前端 / 控制台打印进度。

    # 实例化限速器
    limiter = RateLimiter(cfg.rate)

   # 建代理池，没配代理就是一个直连client，配了代理就是一个代理一个client
    try:
        proxy_pool = ProxyPool(cfg.proxies,cfg.timeout)
    except ValueError as e:
        # 代理全都是坏的，无法建client
        yield {"type": "baseline", "ok": False, "reason": str(e)}
        return
    # 有个别代理建不出来：提示一下，但剩下的还能用，不妨碍扫描
    for name, reason in proxy_pool.take_newly_down():
        yield {"type": "proxy_down", "proxy": name, "reason": reason}
    # 开工体检（配了代理才做）：每个代理各发一个请求，通不过的直接停用。
    # 只要有一个通得过，就说明目标是通的，那通不过的就是代理自己的问题。
    # 不做这一步的话，一堆坏代理里混着好代理时，基线探测那几次请求很可能全撞在坏代理上，被误判成“目标连不上”
    if cfg.proxies:
        def check(entry):
            # 单个代理体检函数
            # 通了返回None，没通返回原因
            limiter.wait()
            try:
                # 发起测试请求，使用随机路径，避免固定路径被站点特殊拦截
                # 状态码 404 / 403 / 500 都属于正常 HTTP 响应，不代表代理故障
                entry["client"].get(join_url(base_url,random_path()))
            except httpx.HTTPError as e:

                return f"{type(e).__name__}: {e}"

        usable = proxy_pool.usable()

        # 使用线程池并发体检，最大并发数取配置线程数和可用代理数量的较小值，避免无效并发
        with ThreadPoolExecutor(max_workers=min(len(usable), cfg.threads)) as checkers:
            # map 会保持顺序：返回的 reasons 列表和 usable 列表下标一一对应
            reasons = list(checkers.map(check, usable))  # reasons 和 usable 一一对应
        if all(reasons):
            # 一个都通不过：要么目标连不上，要么代理全坏了
            proxy_pool.close()
            yield {"type": "baseline", "ok": False, "reason": f"{reasons[0]}（{len(usable)} 个代理都没通过开工体检）"}
            return

        # 遍历匹配：把体检失败的代理调用 pause 标记为停用
        for entry, reason in zip(usable, reasons):  # zip(a,b)把两份数据一一对齐，像表格一样
            if reason:
                proxy_pool.pause(entry, f"开工体检没通过：{reason}")

        # 取出本次体检新增标记失效的代理，输出告警日志给上层展示
        for name, reason in proxy_pool.take_newly_down():
            yield {"type": "proxy_down", "proxy": name, "reason": reason}


    start = time.perf_counter()  # 起始时间
    errors = 0  # 失败次数
    hits = 0  # 命中次数
    scanned = 0  # 扫描进度
    error_sample = None  # 和 scanned、errors 放一起

    filtered = 0  # 计数：后面扫描时，被判定为兜底页面、当成误报过滤掉的条目数量


    def send(url):
        """发一个请求：失败就换一个 Client 再试，全部试完还失败就返回 (None, 原因)"""
        reason, failed = "没有可用的代理", []  # failed：这条请求已经在哪些代理（的下标）上失败过
        for _ in range(cfg.retries + 1):  # 第一次 + retries 次重试
            limiter.wait()  # 每次真正发请求之前都过一次限速，重试也不例外
            idx, client = proxy_pool.acquire(exclude=failed)
            if client is None:
                break  # 一个能用的都没有了
            try:
                res = client.get(url)
            except httpx.HTTPError as e:
                reason = f"{type(e).__name__}: {e}"
                failed.append(idx)
                continue  # 不急着怪这个代理：换下一个重试，等成功了才能确认是谁的问题
            proxy_pool.finish(idx, failed)
            return res, None
        return None, reason

    # ------------------基线探测-----------------------------------------------------------------------------------------

    baseline = []  # 存 3 次随机探测的样本：`(http状态码, 处理后的页面文本)`
    baseline_status = set()  # 集合，保存探测到的兜底页面的状态码（比如 {200,403}）
    baseline_error = None  # 标记连通性异常，比如目标连不上、超时

    for _ in range(3):
        # 生成一个基本上不可能存在的路径，去访问
        probe = random_path()
        res, baseline_error = send(join_url(base_url, probe))
        if res is None:
            # 换了代理重试还是失败：目标根本连不上（或者代理都不可用），没必要再把几千条字典挨个试一遍
            break
        # 如果访问这个不可能存在的路径仍然返回正常的状态码（白名单之内的），那就记录下来，方便后边比对去确定是不是设计好的陷阱页
        if res.status_code in status_whitelist:
            baseline.append((res.status_code, res.text.replace(probe, ""))) # 保存状态码以及去掉随机路径后的响应体文本，用于后续对比
            baseline_status.add(res.status_code)
    if baseline_error:
        proxy_pool.close()
        yield {"type": "baseline", "ok": False, "reason": baseline_error}
        return  # 连不上就直接 return：基线探测顺便成了开工前的连通性检查，不会再出现“2400 条全失败”却不知道为什么。
    yield {"type": "baseline", "ok": True, "catch_all": bool(baseline), "statuses": sorted(baseline_status)}

    # ------------------基线探测结束--------------------------------------------------------------------------------------


    def worker(word):
        # 子线程执行任务，单个路径探测函数
        t0 = time.perf_counter()  # 给每条请求计时
        res, reason = send(join_url(base_url, word))
        if res is None:
            # 换了代理、重试过了还是失败，才算这条请求失败
            return {"type": "error", "reason": reason}

        # 如果baseline存在并且请求状态码在基线探测得到的样本状态码中，那就进入下一步判断
        if baseline and res.status_code in baseline_status:
            # 就比对一下指纹，看全是相同的陷阱页面还是说真的响应成功
            hit_fp = fingerprint(res.text.replace(word, ""))   # 去除路径word与上边探测基线操作相同
            # 下面进行比对，要求状态码相同并且文本相同
            # 但是这里又对基线样本的文本进行删除word是为什么？
            # 是因为如果你扫的路径刚好原本就存在于返回的页面，这时候你在对扫描拿到的样本进行删除word的时候也会把原页面存在的“word“删掉
            # 比如原页面长这样 ，你扫描的路径是  "span"  拿到<div>页面错误：路径 /span 无效，<span>404</span></div>
            # 这时候你去删除span，会把原来的标签页删掉，所以要对基线样本也进行删除word操作
            if any(bs == res.status_code and fingerprint(b_text.replace(word, "")) == hit_fp for bs, b_text in baseline):
                return {"type": "filtered"}
        return {
            # 判断命中
            "type": "hit" if res.status_code in status_whitelist else "miss",
            "path": word,
            "url": str(res.url),
            "status": res.status_code,
            "length": len(res.content),
            "elapsed": round(time.perf_counter() - t0, 3),
        }
    # 创建线程池，指定最大线程数量
    pool = ThreadPoolExecutor(max_workers=cfg.threads)
    interrupted = False  # 标记是否被ctrl+c打断，这里声明默认没有被打断，如果后边被打断就修改为TRUE
    error_streak = 0  # 连续失败了几条请求（只要有一条没失败就清零）
    abort_reason = None  # 不为 None 表示扫描是被提前中止的，里面是中止原因
    try:
        # 把所有字典任务全部提交到线程池
        futures = [pool.submit(worker,w) for w in words]
        # as_completed：哪个任务先完成，就先返回哪个future，不按提交顺序
        for fut in as_completed(futures):
            # 返回的event就是上边的worker最后return的字典
            event = fut.result()
            scanned +=1

            if event["type"] == "error":
                errors += 1
                error_streak += 1
                if error_sample is None:
                    error_sample = event["reason"]
            else:
                error_streak = 0  # 这一条没失败，连续计数清零
            if event["type"] == "filtered":
                filtered += 1

            elif event["type"] == "hit":
                hits += 1
                yield event
            # 每隔20条就推送一次任务进度
            if scanned % 20 == 0 or scanned == total:
                yield {
                    "type": "progress", "scanned": scanned, "total": total,
                    # round3 是保留三位小数
                    "time_cost": round(time.perf_counter() - start, 3),
                    # 这个是取时差与一的（-6）次方的最大值，相当于给他设定了一个最小时间，小于-6次方的都按这个算
                    "speed": scanned / max(time.perf_counter() - start, 1e-6),
                }
            # 代理池里刚有代理被停用：告诉外面
            for name, reason in proxy_pool.take_newly_down():
                yield {"type": "proxy_down", "proxy": name, "reason": reason}
            # 连续这么多条都失败，说明目标挂了或者代理全失效了，再扫下去没意义
            if error_streak >= MAX_ERROR_STREAK:
                abort_reason = f"连续 {error_streak} 条请求失败（目标不可达，或代理全部失效）"
                break
    except KeyboardInterrupt:
        # 用户按下ctrl+c 捕获中断信号
        interrupted = True

    finally:
        # 关闭线程池：wait=True等待正在运行的任务跑完；cancel_futures=True取消还没开始排队的任务
        pool.shutdown(wait=True, cancel_futures=True)
        proxy_pool.close()

        # 根据是否中断，推送结束事件

    if interrupted:
        yield {"type": "interrupted", "scanned": scanned, "errors": errors, "error_sample": error_sample,
               "hits": hits, "filtered": filtered, "time_cost": round(time.perf_counter() - start, 3)}

    elif abort_reason:
        yield {"type": "aborted", "reason": abort_reason, "scanned": scanned, "errors": errors,
               "error_sample": error_sample,
               "hits": hits, "filtered": filtered, "time_cost": round(time.perf_counter() - start, 3)}
    else:
        yield {"type": "done", "total": total, "errors": errors, "error_sample": error_sample,
               "time_cost": round(time.perf_counter() - start, 3), "hits": hits, "filtered": filtered}










