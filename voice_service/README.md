# 语音对话服务（原型）

基于 **Pipecat 1.17** 的实时语音对话层，把 OpenHarness 智能体网关包装成“能听、能说、能被打断”的语音助手。
智能体本身（工具、技能、权限、会话持久化）完全复用现有网关，本服务只负责“耳朵和嘴巴”。

```
浏览器麦克风 ──PCM 16k──▶ Silero 人声检测 ─▶ Smart Turn v3 轮次判断 ─▶ SenseVoice 识别
                                                                          │
浏览器扬声器 ◀──PCM 24k── Kokoro 按句合成 ◀── 工具播报 / 文本流 ◀── 网关 SSE（OpenHarness）
        ▲                                                                  │
        └──── 用户插话：interrupt 消息清空播放 + 网关 /messages/abort ──────┘
```

全部模型在本机 CPU 上运行，不依赖云服务和 GPU。

## 目录

| 路径 | 说明 |
|---|---|
| `voice_service/server.py` | FastAPI 入口，每个 WebSocket 连接一条 Pipecat 流水线 |
| `voice_service/agent_bridge.py` | 网关桥接：调用 SSE 接口、打断时 abort、工具播报、权限确认 |
| `voice_service/remote_stt.py` | 远程 HTTP ASR 识别（默认，对接推理服务器 `/api/asr/transcribe`） |
| `voice_service/paraformer_stt.py` | 本地 SeACo-Paraformer 识别（支持热词） |
| `voice_service/sherpa_stt.py` | 本地 SenseVoice 识别（sherpa-onnx，不依赖 PyTorch） |
| `voice_service/hotwords.py` | 热词表与同音替换工具 |
| `voice_service/qwen3_tts.py` | Qwen3-TTS 流式 HTTP 合成（默认，对接本地或 GPU 服务器的 `tts-server`） |
| `voice_service/sherpa_tts.py` | Kokoro 中英文合成（sherpa-onnx，纯离线备选） |
| `voice_service/serializer.py` | 浏览器协议：二进制 PCM + JSON 控制消息 |
| `voice_service/config.py` | 配置项（均可用环境变量覆盖） |
| `static/index.html` | 通话测试页 |
| `scripts/start_qwen3_tts.ps1` | 启动本机 Qwen3-TTS 服务（0.6B Base 克隆模式或内置音色模式） |
| `scripts/mock_gateway.py` | 模拟网关，输出与真实网关相同格式的 SSE |
| `scripts/e2e_interrupt.py` | 自动联调：模拟用户说话、插话，校验全链路并输出耗时 |

## 安装

```powershell
cd agent\voice_service
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 下载模型（约 500MB）
mkdir models; cd models
curl.exe -L -O https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2
curl.exe -L -O https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/kokoro-multi-lang-v1_1.tar.bz2
tar -xjf sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2
tar -xjf kokoro-multi-lang-v1_1.tar.bz2
# 默认识别引擎 SeACo-Paraformer large（约 950MB，ModelScope：iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch）
# 放到 models\seaco-paraformer-large-zh\ 目录（需包含 model.pt、config.yaml、tokens.json、seg_dict 等）
```

> 使用独立虚拟环境，避免 Pipecat 的依赖影响 agent 主环境。

## 运行

```powershell
# 连接真实网关（默认 http://localhost:2416/agent/api/v1）
.\.venv\Scripts\python.exe -m voice_service.server
# 浏览器打开 http://localhost:2417 ，填入 Web 端登录令牌即可通话
```

麦克风权限要求 **HTTPS 或 localhost**；局域网其他电脑访问需要配置 HTTPS 反向代理（并开启 WebSocket 转发）。

### 无网关联调

```powershell
.\.venv\Scripts\python.exe scripts\mock_gateway.py          # 终端 1
$env:VOICE_GATEWAY_BASE_URL='http://127.0.0.1:2499/agent/api/v1'
.\.venv\Scripts\python.exe -m voice_service.server           # 终端 2
.\.venv\Scripts\python.exe scripts\e2e_interrupt.py          # 终端 3
```

## 配置项

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `VOICE_GATEWAY_BASE_URL` | `http://localhost:2416/agent/api/v1` | 智能体网关地址 |
| `VOICE_PORT` | `2417` | 服务端口 |
| `VOICE_ASR_ENGINE` | `remote` | 识别引擎：`remote`（远程服务器 ASR，默认）/ `paraformer`（本地 SeACo-Paraformer）/ `sensevoice`（本地轻量） |
| `VOICE_ASR_BASE_URL` | `https://58.216.139.134:27517` | 远程 ASR 服务地址（`remote` 引擎） |
| `VOICE_ASR_LANG` | `zh-CN` | 远程 ASR 识别语言 |
| `VOICE_ASR_VERIFY_SSL` | `false` | 远程 ASR 是否校验 HTTPS 证书（自签证书设为 `false`） |
| `VOICE_ASR_API_KEY` | 空 | 远程 ASR 鉴权令牌（如服务端开启鉴权时填写） |
| `VOICE_HOTWORDS_FILE` | `hotwords.txt` | 热词表；每行一个词，`错词=>正词` 表示同音替换（远程与本地识别都会生效） |
| `VOICE_ASR_LANGUAGE` | `zh` | 识别语言（SenseVoice） |
| `VOICE_TTS_ENGINE` | `qwen3` | 合成引擎：`qwen3`（HTTP 流式 Qwen3-TTS，默认）/ `kokoro`（本地离线 Kokoro） |
| `VOICE_TTS_BASE_URL` | `http://58.216.139.134:27517` | Qwen3-TTS 服务地址（默认连公司推理服务器，也可改 `http://127.0.0.1:8890` 连本机） |
| `VOICE_TTS_MODE` | `customvoice` | 合成模式：`customvoice`（固定音色+情绪指令，默认）/ `voicedesign` / `clone` |
| `VOICE_TTS_STREAM_MODE` | `audio` | 流式协议：`audio`（远程裸流首包 ~40ms）/ `sse` / `raw`（本地 `qwentts.cpp`） |
| `VOICE_TTS_VOICE` | `vivian` | 目标音色名（内置：`vivian`/`serena`/`uncle_fu`/`dylan`/`eric` 等） |
| `VOICE_TTS_SEED` | `-1` | 采样种子（`-1` 不发送，兼容远程服务器；本地 `qwentts.cpp` 可设 `42`） |
| `VOICE_TTS_TRIM_SILENCE` | `true` | 自动裁切每句开头多余纯静音，减少句间停顿 |
| `VOICE_TTS_MIN_SENTENCE_CHARS` | `10` | 短句合并阈值（少于该字数并入下一句，0 表示关闭） |
| `VOICE_TTS_WARMUP` | `true` | 启动时自动预热一句并探活 |
| `VOICE_TTS_SPEAKER_ID` | `50` | Kokoro 音色编号（`kokoro` 引擎使用） |
| `VOICE_TTS_SPEED` | `1.05` | 语速（`kokoro` 引擎使用） |
| `VOICE_VAD_START_SECS` | `0.25` | 持续说话多久才算开口（调大可减少误打断） |
| `VOICE_VAD_STOP_SECS` | `0.5` | 静音多久切出一个语音段送去识别 |
| `VOICE_VAD_CONFIDENCE` | `0.7` | 人声置信度阈值（嘈杂环境可调高） |
| `VOICE_TURN_MODE` | `timeout` | 轮次判断：`timeout` 静音超时（中文推荐）/ `smart` Smart Turn v3 语义模型 |
| `VOICE_TURN_TIMEOUT_SECS` | `0.8` | timeout 模式下，最后一段识别后再静音多久判定“说完了” |

> [!NOTE]
> Smart Turn v3 在中文口语上容易把句中停顿判成说完，实测会把“设备点检一般包括哪些内容”切成三轮，所以默认改用静音超时。

## 真实网关联调

```powershell
# 令牌通过正式登录接口获取（本地后端示例）
$r = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:2415/Auth/Login -ContentType 'application/json' -Body '{"account":"admin","password":"***"}'
$env:E2E_TOKEN = $r.backResult.token
$env:E2E_Q1 = '设备点检一般包括哪些内容？'
$env:E2E_Q2 = '等一下，简单说三条就行。'
.\.venv\Scripts\python.exe -u scripts\e2e_interrupt.py
```

自动联调会检查：第一句是否被识别为完整的一轮、是否有正文回答（不只是工具播报）、插话能否打断、追问能否接上上下文。

## 网关侧改动

`MessageRequest` 新增可选字段 `voice_mode`（默认 `false`）。为 `true` 时，本轮在**系统提示词**末尾追加口语化约束
（短句、先说结论、不用 Markdown、写入前口头确认），不写入用户文本和会话历史。对现有调用方无影响。

## 已知限制（下一阶段）

1. **生成中途被打断的那一轮不会写入会话历史**：网关只在一轮完整结束时保存。本服务会把“上一问 + 已回答的开头”附在下一句前面兜底；正式方案需要网关在 abort 时保存“用户实际听到的部分”。（若模型已生成完、只是播放被打断，则历史正常保存。）
2. **执行工具时的插话**：网关只在事件之间检查中断，正在执行的工具会跑完再停，这符合“写入类操作不硬杀”的预期，但还不能在工具循环中途插入新指令。
3. **回声消除依赖浏览器**：外放场景需要实测，必要时戴耳机或改用 WebRTC 传输。
4. **中文停顿会被切成两轮**：如“等一下，我想问五号线”可能拆成两句；目前靠“补充上一句”合并，可调大 `VOICE_VAD_STOP_SECS` 或换语义轮次判断。
5. **音色**：Kokoro 中文音色偏播音腔；后续可换 CosyVoice / ZipVoice 做“小锦”专属音色（需要 GPU 或云服务）。
6. **热词**：已改用 SeACo-Paraformer 并支持热词（[hotwords.txt](hotwords.txt)）。完全同音的词（如“家具/夹具”）热词也分不清，需写成 `家具=>夹具` 替换规则。建议从 MES 主数据（设备号、工序、物料）定期生成热词表。
