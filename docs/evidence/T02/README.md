# T02 Ollama 探针

`uv sync --locked --python 3.12` 后运行 `uv run --locked cartremedy doctor`。真实 Ollama 0.40.4，Qwen3.5 9B Q4_K_M，Mac M3 Max/36 GiB，8,192 ctx、温度 0、1024 max tokens，推理使用 GPU。完整 digest 随输出记录。

- 单工具得到夹具 SKU，多轮根据 SKU 调用库存工具并正确回答 37；空工具结果正确报告未找到。
- 原生图片请求正确返回红色；thinking on/off 均观察到对应字段行为，未保留隐藏推理文本。
- 每次模型响应记录 prompt/output token、加载与生成耗时。首轮 6.960 秒含 5.668 秒加载；停止流实验在收到首个文本块后关闭 HTTP 响应，未采集 Ollama 后端停止时刻。
- `uv run --locked pytest -q` 验证超时、拒绝连接、空模型输出、HTTP 503、远程重定向和远端 URL 区分。第一次拒绝连接测试因 macOS 对只绑定端口返回超时，通过关闭临时端口后重测修复测试夹具。

[真实模型输出](doctor.jsonl) · [设备及上下文](runner.txt) · [确定性测试](unit.log)
