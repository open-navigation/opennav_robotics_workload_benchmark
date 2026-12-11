# Gemma-4 31B VLM server for the Intel Robinson Bay platform.
#
# Base image
FROM ghcr.io/ggml-org/llama.cpp:server-intel
# FOR VULKAN
# FROM ghcr.io/ggml-org/llama.cpp:server-vulkan

ENV PATH=/app:$PATH

# Single benchmark model/quant (identical on AMD, Orin, and Thor).
ENV LLAMA_MODEL=ggml-org/gemma-4-31B-it-GGUF:Q4_K_M
ENV LLAMA_PORT=8080
# Persist -hf downloads to the mounted HuggingFace cache volume.
ENV LLAMA_CACHE=/root/.cache/huggingface

# Intel GPU runtime knobs for SYCA (REMOVE FOR VULKAN)
ENV ONEAPI_DEVICE_SELECTOR=level_zero:0
ENV ZES_ENABLE_SYSMAN=1
ENV UR_L0_ENABLE_RELAXED_ALLOCATION_LIMITS=1
# FOR VULKAN
# ENV VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/intel_icd.json
# ENV LLAMA_ARG_DEVICE=Vulkan0

EXPOSE 8080

# Auto-launch the OpenAI-compatible server on `docker run`.
ENTRYPOINT ["/bin/bash", "-c", "exec llama-server -hf \"$LLAMA_MODEL\" --host 0.0.0.0 --port \"$LLAMA_PORT\" --log-file /var/log/llama/server.log \"$@\"", "--"]
