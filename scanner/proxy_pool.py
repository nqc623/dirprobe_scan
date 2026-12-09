import ssl
import threading
import httpx

MAX_FAILS = 3  # 一个代理被“确认失败”这么多次，就停用它

# -----------------------------------代理池开始---------------------------------------------
class ProxyPool:
    # 没配代理：池子里只有一个“直连”Client。
    # 配了代理：一个代理一个 Client，轮流使用。
    # 注意：只要配了代理，池子里就没有直连的 Client，所以永远不会“悄悄改成直连”。
    # 把config.py处理好的proxies（代理列表）传入
    def __init__(self, proxies: list, timeout: float):
        self.entries = []  # 用来存每个代理信息，形式是字典：{"name": 名字, "client": 它的Client, "fails": 被确认失败的次数, "down": 是否已停用}
        self.newly_down = []  # 用来存最近被停用的代理：(名字, 原因)。等 scan 取走去打印
        self._next = 0  # 轮询游标：下一个该轮到第几个，具体用作entry里边的下标
        self._lock = threading.Lock()  # 多个线程同时取代理、改计数，要加锁

        #   创建一个ssl上下文，自带ca证书，所有client共用这一个上下文
        ssl_context = ssl.create_default_context()

        # 下面对代理情况进行记录-----
        # 没有传入代理就记录一条直接连接
        if not proxies:
            self._add("直连",httpx.Client(timeout=timeout,follow_redirects=False,verify=ssl_context))

        for proxy in proxies:
            try:
                # httpx 的代理是绑在Client上的所以一个代理地址对应一个Client，
                # httpx请求自带proxy参数，只要传入就可以通过代理转发流量
                client = httpx.Client(timeout=timeout,follow_redirects=False,verify=ssl_context,proxy=proxy)
            except Exception as e:
                # 地址写错（比如没写 http://）、socks 代理但没装 httpx[socks]：这个代理一开始就用不了
                # 加入记录并把client设为None
                self._add(proxy, None, f"{type(e).__name__}: {e}")
            else:
                self._add(proxy,client)  # 加入正常代理记录
        # 初始化校验：如果所有代理条目全部标记为 down（不可用），直接抛出异常输出代理名字+原因
        if all(entry["down"] for entry in self.entries):
            raise ValueError("没有一个能用的代理：" + "；".join(f"{name}（{reason}）" for name, reason in self.newly_down))

    # 添加代理信息函数-----------------------------------
    def _add(self, name, client,reason=""):
        """  add: 内部辅助方法：向 entries以及newly_down添加数据
            :param name: 代理名称（地址 / "直连"）
            :param client: httpx.Client 对象，如果传 None 代表这个代理一开始就失效
            :param reason: 失效原因，client 为 None 时填写
         """
        # 添加条目 ：down状态由client是否为None决定
        self.entries.append({
            "name": name,
            "client": client,
            "fails": 0,
            "down": client is None
        })
        # 如果是client是None,就把这条加入newly_down（最近被停用的代理）
        if client is None:
            self.newly_down.append((name,reason))

    # 代理轮询函数-------------------------------------
    def acquire(self,exclude=()):
        """
            获取一个可用代理（轮询策略）
            :param exclude: 元组，里面放本次请求已经失败过的代理下标，重试时优先避开它们
            # 这里默认是空的，实际调用时，会传入参数

            :return: (idx, client)
                idx：拿到的代理在 entries 中的下标；client：对应的 httpx.Client
                如果全部代理都停用了，返回 (None, None)
        """
        # 进入锁保护区域，保证读取和修改 _next、entries 是原子操作
        with self._lock:
            # 两轮筛选：
            # 第一轮 skip_failed=True：优先跳过 exclude 里面已经失败过的代理
            # 如果第一轮遍历完找不到可用的，第二轮 skip_failed=False：不再跳过，只要没停用就可以拿（只剩一个可用代理的场景）
            for skip_failed in (True,False):
                # 循环次数等与代理数量
                for _ in range(len(self.entries)):
                    # 轮询取下标：
                    idx = self._next % len(self.entries)  # 0,1,2,...,0,1,2 这样轮着来
                    self._next += 1
                    entry = self.entries[idx]
                    # 判断跳过条件：已经停用或者
                    # 第一轮：idx在传入的已经失败过的代理里边就直接跳过
                    # 第二轮：失败过并且已经停用才跳过
                    # 第一轮更严格，找到能用的代理就返回了，找不到第二轮就放宽要求
                    if entry["down"] or (skip_failed and idx in exclude):
                        continue

                    # 找到可用代理，返回下标和客户端
                    return idx, entry["client"]
        # 两轮都没找到可用代理
        return None, None


    # 回调函数
    def finish(self, idx, failed):
        """
        请求完成后回调：通知代理池本次请求最终成功了
        :param idx: 最终成功的那个代理的下标
        :param failed: list/tuple，本次重试过程中之前失败过的代理下标集合
        逻辑：
            1. 成功的代理自己的失败计数清零
            2. 其他之前失败的代理：计数 +1；达到阈值（3）就停用
            3. 如果失败列表里刚好是当前这个代理（只剩一个代理反复重试），不计数，避免误杀
        """
        with self._lock:
            # 当前成功代理，失败次数重置为 0
            self.entries[idx]["fails"] = 0

            # 遍历本次请求所有之前失败过的代理下标
            for f in failed:
                # 如果失败的那个下标刚好等于本次成功下标：跳过，不统计失败
                if f == idx:
                    continue
                entry = self.entries[f]
                entry["fails"] += 1
                # 判断是否达到停用阈值，并且现在还没有被停用
                if entry["fails"] >= MAX_FAILS and not entry["down"]:
                    self._pause(entry, f"连续失败 {MAX_FAILS} 次")



    def pause(self, entry, reason):
        """
        外部公开方法：手动停用某个代理，一般用于代理池启动体检扫描
        :param entry: entries 里面的代理条目字典
        :param reason: 停用原因字符串
        """
        with self._lock:
            self._pause(entry, reason)

    def _pause(self, entry, reason):
        """
        内部真正执行停用的函数，调用前必须已经持有锁
        :param entry: 代理条目字典
        :param reason: 停用原因
        """
        entry["down"] = True
        self.newly_down.append((entry["name"], reason))

    def usable(self) -> list:
        """
        返回当前所有还没有被停用的代理条目列表，用于外部查看可用代理状态
        :return: list，元素就是 entries 中的可用条目字典
        """
        with self._lock:
            return [entry for entry in self.entries if not entry["down"]]

    def take_newly_down(self) -> list:
        """
        取出并且清空 newly_down 列表，给外部打印日志；取走之后新的停用记录才会继续填充
        :return: list[(name, reason)]
        """
        with self._lock:
            newly_down, self.newly_down = self.newly_down, []
        return newly_down


    def close(self):
        """
        关闭代理池：循环关闭所有已经创建的 httpx.Client，释放连接资源，程序退出前调用
        """
        for entry in self.entries:
            if entry["client"]:
                entry["client"].close()

    # -----------------------------------代理池结束---------------------------------------------






