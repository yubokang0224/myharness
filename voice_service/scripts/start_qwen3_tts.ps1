# 启动本机 Qwen3-TTS 合成服务
# 支持三种模式：
#   voicedesign : 1.7B 情感与风格指令模型（推荐，逐句动态控制喜怒哀乐）
#   base        : 0.6B 基础克隆模型（配合参考音色实现多情绪克隆切换）
#   customvoice : 0.6B 内置固定说话人模型（vivian / serena 等）
# 用法示例：
#   .\scripts\start_qwen3_tts.ps1
#   .\scripts\start_qwen3_tts.ps1 -Mode base -Port 8890

param(
    [ValidateSet("voicedesign", "base", "customvoice")]
    [string]$Mode = "voicedesign",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8890,
    [string]$Lang = "Chinese",
    [string]$QwenTtsRoot = $(if ($env:QWENTTS_CPP_DIR) { $env:QWENTTS_CPP_DIR } else { "" })
)

$ErrorActionPreference = "Stop"

if (-not $QwenTtsRoot) {
    throw "请通过参数 -QwenTtsRoot 或环境变量 QWENTTS_CPP_DIR 指定 qwentts.cpp 目录"
}

$exe = Join-Path $QwenTtsRoot "build-cpu-local\tts-server.exe"
$codec = Join-Path $QwenTtsRoot "models\qwen-tokenizer-12hz-Q8_0.gguf"
$modelName = switch ($Mode) {
    "voicedesign" { "qwen-talker-1.7b-voicedesign-Q8_0.gguf" }
    "customvoice" { "qwen-talker-0.6b-customvoice-Q8_0.gguf" }
    default       { "qwen-talker-0.6b-base-Q8_0.gguf" }
}
$model = Join-Path $QwenTtsRoot "models\$modelName"

foreach ($p in @($exe, $model, $codec)) {
    if (-not (Test-Path $p)) {
        throw "未找到所需文件：$p（可通过 -QwenTtsRoot 或环境变量 QWENTTS_CPP_DIR 指定目录）"
    }
}

Write-Host "启动本地 Qwen3-TTS 服务：模式=$Mode，监听=${BindHost}:${Port}，语言=$Lang"
& $exe --model $model --codec $codec --lang $Lang --host $BindHost --port $Port
