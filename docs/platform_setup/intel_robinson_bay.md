# Intel Robinson Bay: Gemma-4 31B VLM Setup & Runtime

Serve Gemma-4 31B as an OpenAI-compatible VLM endpoint on the Intel Robinson Bay platform using llama.cpp. The server
listens on `http://localhost:8080/v1`, which the benchmark's [`vlm_params.yaml`](https://github.com/open-navigation/opennav_robotics_workload_benchmark/blob/main/opennav_benchmark_ai_workload/opennav_benchmark_vlm/config/vlm_params.yaml) already targets out of the box.

> Benchmark note: All four platforms (AMD Strix Halo, Jetson Orin, Jetson Thor, Intel Robinson Bay) run the
> *identical* model `ggml-org/gemma-4-31B-it-GGUF:Q4_K_M` through `llama-server`.
> Keep the model and quant identical across platforms for a valid 1:1 comparison.

---

## 1. BIOS Settings

Enter the BIOS and set the following:

- **Power mode:** CRB Setup → CRB Advanced → Power and Performance → CPU - Power Management Control →
  Config Base Power Configurations → Configurable Base Power Boot Mode = **Max Assured Power**
- **Intel TCC:** Intel Time Coordinated Computing → Intel TCC Mode = **Enabled**
- **Fan control:** Hardware Monitor → Smart Fan = **Disabled**

Save and reboot.

---

## 2. Docker

Install Docker Engine (https://docs.docker.com/engine/install/ubuntu/):

```bash
# Add Docker's official GPG key:
sudo apt update
sudo apt install ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc

# Add the repository to Apt sources:
sudo tee /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Signed-By: /etc/apt/keyrings/docker.asc
EOF

sudo apt update
sudo apt install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

sudo groupadd docker
sudo usermod -aG docker $USER
newgrp docker
docker run hello-world
```

---

## 3. Create Llama Cache Directory

```
mkdir ~/llamacpp_cache
```

### Model Notes

- Model: `ggml-org/gemma-4-31B-it-GGUF` (multimodal, text + image). Default quant
  `Q4_K_M` (~18.7 GB) fits the unified memory; do not change it unless you
  also change it on the Jetsons and AMD Strix Halo.
llama.cpp version: the gemma4 architecture requires a recent llama.cpp build (the GGUF was produced with llama.cpp release ≈ b8778). If the server errors unknown model architecture: 'gemma4', the container's llama.cpp is too old. Pull a newer llama_cpp Intel image. (The technician hit this exact error running Gemma-4 via an older Ollama/llama.cpp build.)
- `llama-server -hf` downloads the GGUF and its vision projector (`mmproj`) into
  `LLAMA_CACHE` (set to `/root/.cache/huggingface` in the image). The run command's
  `-v $PWD/llamacpp_cache:/root/.cache` mount (section 7) persists these across restarts.

---

## 4. Metrics Capture

The metrics capture script needs `psutil`:

```bash
sudo apt install python3-psutil
```

On Intel Robinson Bay the GPU, memory-bandwidth and power metrics need root (perf PMUs, RAPL, MSRs, DRM
fdinfo and debugfs). `run_benchmark.sh` runs a root-owned copy of the capture script through a passwordless
sudoers rule limited to that one command. Run from the repository root:

```bash
# Install root-owned copies of the capture scripts (re-run after pulling changes to them;
# run_benchmark.sh warns when the installed copy differs from the repository)
sudo install -d -m 0755 /usr/local/lib/opennav_benchmark
sudo install -m 0755 -o root -g root \
  opennav_benchmark_pipeline/scripts/capture_system_metrics.py \
  opennav_benchmark_pipeline/scripts/hardware_platforms.py \
  /usr/local/lib/opennav_benchmark/

# Allow your user to run only that script as root without a password
echo "$USER ALL=(root) NOPASSWD: /usr/bin/python3 -I /usr/local/lib/opennav_benchmark/capture_system_metrics.py *" \
  | sudo tee /etc/sudoers.d/opennav-benchmark-metrics
sudo chmod 0440 /etc/sudoers.d/opennav-benchmark-metrics
sudo visudo -cf /etc/sudoers.d/opennav-benchmark-metrics

# Verify: should print the allowed command without asking for a password
sudo -n -l /usr/bin/python3 -I /usr/local/lib/opennav_benchmark/capture_system_metrics.py
```
