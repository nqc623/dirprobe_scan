import tomllib  # 内置库，用来解析toml配置文件
from dataclasses import dataclass, field, fields
# dataclass快速定义数据类，自动生成 `__init__` 等样板代码；
# `field` 用来处理可变默认值；`fields` 获取类所有字段元信息。
# `ValueError` 是 Python 内置的标准异常。一句话：**语法没错，但传入的值本身不合法、不符合要求，就抛它。**
# --------------配置类开始--------------------------------------
@dataclass
# 声明这个下面声明class可以直接写参数，
# 原来的写法是
# class test:
#   def __init__(self,a,b,c,v,f,g)
#       self.a=....
#       self.b=....
class ScanConfig:
    url: str = ""  # 目标，必填（命令行或配置文件至少给一处）
    dict_path: str = ""  # 字典文件，必填
    status: str = "200,301,302,403"  # 命中状态码白名单
    threads: int = 10  # 并发线程数
    rate: float = 0.0  # 全局限速（请求/秒），0 = 不限
    timeout: float = 10.0  # 单请求超时秒数
    output: str = "result/result.txt"  # 结果文件
    retries: int = 2  # 一条请求失败后最多重试几次，每试一次换一个代理
    # proxies 的默认值是“一个空列表”。列表是可变对象，不能直接写 = []（那样所有实例会共用同一个列表），
    # 所以写 field(default_factory=list)：意思是“每新建一个实例，就各自造一个新列表”
    proxies: list = field(default_factory=list)  # 代理地址列表，一个代理一个地址
    proxy_file: str = ""  # 代理文件：一行一个地址，会和 proxies 合在一起
    config_path: str = "config.example.toml"

    # `_post_init__` 在自动生成的 `__init__` 结束后自动运行。
    # 这里把逗号分隔的状态码字符串转成整数列表；格式错直接抛异常。
    def __post_init__(self):
        try:
            self.status_codes = [int(i) for i in str(self.status).split(",")]
        except ValueError:
            raise ValueError(f"status 格式不对：{self.status!r}，应该像 200,301,302 这样写") from None
# -----------------------------------读文件的两个函数开始---------------------------------------------
def load_config_file(path: str) -> dict:
    """读配置文件，返回一个字典。
    文件不存在会抛 OSError；格式写错会抛 tomllib.TOMLDecodeError（它是 ValueError 的子类）"""
    with open(path, "rb") as f:  # tomllib 只接受二进制方式打开的文件，所以是 "rb"
        return tomllib.loads(f.read().decode("utf-8-sig"))  # utf-8-sig：记事本存成的“带 BOM 的 UTF-8”也能读


def load_proxy_file(path: str) -> list:
    """读代理文件：一行一个代理，空行和 # 开头的注释跳过"""
    proxies = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                proxies.append(line)
    return proxies
# -----------------------------------读文件的两个函数结束---------------------------------------------

# 规范化代理地址，加上协议头http://
def normalize_proxy(proxy: str) -> str:
    # 比如127.0.0.1--》http://127.0.0.1
    proxy = proxy.strip()
    if "://" not in proxy:
        proxy = "http://"+proxy
    return proxy


def _check_value(values:dict, where:str):
    """检查一组配置值：名字必须是 ScanConfig 里有的，类型要和默认值一致。
        where不是具体路径，在用法里边穿的就两个参数，“命令行”和“配置文件” 用来区分这两个"""
    defaults = ScanConfig()
    known = {f.name for f in fields(defaults)}  # ScanConfig里边所有配置项的名字,fields用于读取所有元数据
    for name, value in values.items():
        if value is None:
            continue  # None 表示这一项没给，不用检查
        if name not in known:
            raise ValueError(f"{where}里有未知的配置项：{name}")
        want = type(getattr(defaults, name))  # 这一项默认值是什么类型

        # isinstance(obj,type)判断obj是不是type类型
        # 例外：小数项写成整数是允许的，rate = 5 和 rate = 5.0 一个意思
        if not isinstance(value, want) and not (want is float and isinstance(value, int)):
            raise ValueError(f"{where}的 {name} 应该是 {want.__name__}，现在是 {type(value).__name__}")


def merge_config(cli_values:dict,file_value:dict) -> ScanConfig:
    # 三份取值合成一份配置 命令行>配置文件>默认值
    _check_value(cli_values, "命令行")
    _check_value(file_value, "配置文件")

    values = {}
    for f in fields(ScanConfig): # fields返回的是云数据包括键和值
        if cli_values.get(f.name) is not None:  # 命令行传了，听命令行的
            values[f.name]=cli_values[f.name]
        elif file_value.get(f.name) is not None:  # 命令行没传，配置文件里有，听配置文件的
            values[f.name]= file_value[f.name]
    # 把构造好的value解包参数传递给cfg并创建创建实例，
    # 后面扫描都是用这个cfg
    cfg = ScanConfig(**values)

    # 代理有三个来源，--proxy可以写多个，配置文件，代理文件合在一起
    if cfg.proxy_file:
        cfg.proxies = load_proxy_file(cfg.proxy_file)+cfg.proxies
    # 依旧使用集合去重
    proxies,seen = [],set()
    for p in cfg.proxies:
        p = normalize_proxy(p)
        if p not in seen:
            seen.add(p)
            proxies.append(p)

    cfg.proxies = proxies
    return cfg

