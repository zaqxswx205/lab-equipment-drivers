# 冷头温度采集与控温

使用 Keithley 2700 采集多通道温度，使用 IT-M7722 控制制冷机交流驱动。多速率模式在普通通道巡检之间连续读取冷头温度，支持 100 K 无负载精细 PI 和神经网络辅助 PI 对照实验。

## 安装与离线检查

在 Windows 上使用带 Tkinter 的 Python，在项目目录运行以下命令。

```powershell
python -m pip install -r requirements.txt
python -B app.py --no-load-test --multirate --smoke
python -B -m unittest discover -s tests
```

`--smoke` 会打开界面并自动退出，跳过摄像头和 MQTT 服务。完整测试需要桌面环境，部分测试会在本机回环地址临时启动 MQTT 服务。

## 实验入口

| Windows 启动文件 | 采集方式 | 配置文件 |
| --- | --- | --- |
| `start_multirate_test.bat` | 冷头优先多速率，无负载 | `config_multirate.ini` |
| `start_ai_test.bat` | 单速率，无负载 | `config_no_load.ini` |
| `start.bat` | 常规实验，支持加热 | `config.ini` |

第一次打开无负载模式时，程序从 `config.ini` 读取初始设置并禁用加热。实机运行前请核对串口、通道、传感器曲线、功率限制、摄像头和插座绑定。两份 100 K 方案的稳温阶段均为手动结束。采样调度、方案选择和数据复算见[实验说明](NEURAL_HOLD.md)。

## 本地数据

默认采集记录保存在 `session/data/`，离线分析可输出到 `output/`。实验记录、本机无负载配置、MQTT 密钥和设备绑定均由 `.gitignore` 排除。摄像头识别模板、OCR 模型和热模型权重随源码提供。

重新训练会覆盖 `profile/thermal_residual_weights.json`，并在 `metadata` 中写入训练文件名和评估结果。再次发布模型时，请从发布副本中删除该字段。若修改了 `config.ini`，也请先检查其中的数据路径和设备设置。
