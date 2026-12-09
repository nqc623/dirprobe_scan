import os
import typer
from scanner.scanner import scan
from scanner.config import load_config_file, merge_config
# 扫描执行主体，定义命令行参数，调用扫描函数，返回扫描结果
app = typer.Typer(help="dirprobe-web扫描工具")
@app.command()
def main(url: str = typer.Option(None,"-u","--url",help="扫描目标，例如 http://target/"),
         dict_path: str = typer.Option(None,"-d","--dict",help="字典文件位置"),
         status: str = typer.Option(None, "-s", "--status", help="命中状态码白名单（默认 200,301,302,403）"),
         threads: int = typer.Option(None, "-t", "--threads", help="并发线程数（默认 10）"),
         rate: float = typer.Option(None, "--rate", help="全局限速（请求/秒），0=不限（默认 0）"),
         output: str = typer.Option(None,"-o","--output",help="结果写入文件位置（默认 result/result.txt）"),
         timeout: float = typer.Option(None, help="单请求超时秒数（默认 10）"),
         retries: int = typer.Option(None, help="一条请求失败后最多重试几次（默认 2）"),
         proxies: list[str] = typer.Option(None, "--proxy", help="代理地址，可以写多个；不写就直连"),
         proxy_file: str = typer.Option(None, "--proxy-file", help="代理文件，一行一个地址"),
         config_path: str = typer.Option(None, "-c", "--config", help="配置文件位置（TOML 格式）"),
         ):

    # 每个参数的默认值都是 None：命令行没传的参数就是 None，这样才能知道“该不该去配置文件里找”。
    # 真正的默认值统一写在 ScanConfig 里（默认值只写一处，不会两边对不上）
    # 命令行传了什么，原样装进字典（名字和 ScanConfig 里的配置项一一对应）
    cli_values = {
        "url": url, "dict_path": dict_path, "status": status, "threads": threads,
        "rate": rate, "timeout": timeout, "output": output, "retries": retries,
        "proxies": proxies, "proxy_file": proxy_file,
    }
    # 整合配置
    try:
        file_values = load_config_file(config_path) if config_path else {}
        cfg = merge_config(cli_values, file_values)
    except (OSError, ValueError) as e:
        typer.echo(f"[!] 配置有误：{e}")
        raise typer.Exit(1)

    # url 和字典必须有：命令行和配置文件都没给就报错
    if not cfg.url or not cfg.dict_path:
        typer.echo("[!] 缺少必填项：-u/--url 和 -d/--dict 得在命令行或配置文件里给出")
        raise typer.Exit(1)
    if not os.path.isfile(cfg.dict_path):
        typer.echo(f"[!] 字典文件不存在：{cfg.dict_path}")
        raise typer.Exit(1)


    # 打开结果保存文件，文件不存在就新建，存在就会覆盖
    outfile = open(cfg.output, "w", encoding="utf-8") if cfg.output else None
    events = scan(cfg)
    interrupted = False
    try:
        for event in events:
            kind = event['type']
            if kind == "start":
                proxy_info = f"  代理: {event['proxies']} 个" if event["proxies"] else "  直连（没配代理）"
                typer.echo(
                    f"目标: {cfg.url}  字典: {event['total']} 条  线程: {cfg.threads}{proxy_info}  url:{event['url']}")
            elif kind == "hit":
                print("\r" + " " * 60 + "\r", end="")  # 先擦掉进度行
                typer.echo(f"[{event['status']}] {event['url']}  长度={event['length']}  {event['elapsed']}s")
                if outfile:
                    outfile.write(f"{event['status']}\t{event['url']}\n")
            elif kind == "progress":
                print(
                    f"\r进度 {event['scanned']}/{event['total']}  {event['speed']:.0f} req/s,已运行：{event['time_cost']}s",
                    end="", flush=True)  # flush等于ture实施更新
            elif kind == "baseline":
                if not event["ok"]:
                    typer.echo(f"[!] 扫描中止（目标连不上，或代理不可用）：{event['reason']}")
                    raise typer.Exit(1)  # 以失败状态退出，不再往下扫
                if event["catch_all"]:
                    typer.echo(f"[!] 目标对随机路径也返回 {event['statuses']}，已开启通用页面过滤")
            elif kind == "proxy_down":
                print("\r" + " " * 60 + "\r", end="")  # 先擦掉进度行
                typer.echo(f"[!] 代理已停用 {event['proxy']}：{event['reason']}")
            elif kind == "interrupted":
                print()  # 进度行还停在屏幕上，先换行
                typer.echo(
                    f"[!] 用户中断：已扫 {event['scanned']} 条 | 命中：{event['hits']} | 误报过滤：{event['filtered']} | 失败 {event['errors']} 条")

            elif kind == "aborted":
                print()  # 进度行还停在屏幕上，先换行
                typer.echo(f"[!] 扫描中止：{event['reason']}")
                typer.echo(
                    f"已扫 {event['scanned']} 条 | 命中：{event['hits']} | 失败 {event['errors']} 条，首条失败原因: {event['error_sample']}")
                raise typer.Exit(1)  # 没扫完，按失败退出
            elif kind == "done":
                if event["error_sample"]:
                    typer.echo(f"[!] 首条失败原因: {event['error_sample']}")
                print()
                typer.echo(
                    f"完成: 共 {event['total']} 条 | 命中：{event['hits']}|失败 {event['errors']} 条,总耗时：{event['time_cost']}s")

    except KeyboardInterrupt:
        interrupted = True
    finally:
        events.close()  # 通知 scan 内部取消未开始的任务
        if outfile:
            outfile.close()
    if interrupted:
        print()
        typer.echo("[!] 用户中断，已命中的结果已保留")

if __name__ == "__main__":
    app()