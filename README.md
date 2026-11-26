# 园区联合询价与成交披露

采购窗口协调小工厂按时段联合询价。演练中的工厂、供电方、联系人和报量均为合成。

业务记录使用 [《联合询价披露约定》](docs/exchange.md) 的格式。`data/` 中含各参与方合成单据，可由 Python 3.11.2 读取，无需第三方包。SQLite 来自 Python 自带模块。

## 交换资料

在项目根目录启动本地资料源，可按 JSON 文件名访问记录。

```sh
python3 -m http.server --bind 127.0.0.1 --directory data 8411
```

## 资料校验

```sh
python3 -m unittest discover -s tests -v
```
