# pairwise-mobile-coldstart-deeplink

## 领域

应用开发

## 主题

移动端冷启动闪屏与深链投递

## 说明

闪屏按首帧就绪关闭、深链按登录后投递、令牌刷新按单飞合并。

## 目录

- `mobile/__init__.py`
- `mobile/coldstart.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_coldstart.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
