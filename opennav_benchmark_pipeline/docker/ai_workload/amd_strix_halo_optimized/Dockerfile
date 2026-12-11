# Optimized Gemma-4 31B VLM server for AMD Strix Halo using vLLM, speculative decoding.
#
# Base image
FROM vllm/vllm-openai-rocm:v0.35.0

# Ensure HuggingFace downloads land in the mounted cache volume.
ENV HF_HOME=/root/.cache/huggingface

EXPOSE 8080

ENTRYPOINT ["vllm", "serve", "cyankiwi/gemma-4-31B-it-AWQ-4bit", \
    "--host", "0.0.0.0", \
    "--port", "8080", \
    "--served-model-name", "gemma-4", \
    "--max-model-len", "8192", \
    "--max-num-seqs", "1", \
    "--gpu-memory-utilization", "0.7083", \
    "--limit-mm-per-prompt", "{\"image\": 1, \"video\": 0}", \
    "--mm-processor-cache-gb", "0", \
    "--no-enable-prefix-caching", \
    "--default-chat-template-kwargs", "{\"enable_thinking\":true}", \
    "--enable-auto-tool-choice", \
    "--reasoning-parser", "gemma4", \
    "--tool-call-parser", "gemma4", \
    "--mm-encoder-attn-backend", "ROCM_RDNA_ATTN", \
    "--speculative-config", "{\"method\":\"mtp\",\"model\":\"google/gemma-4-31B-it-assistant\",\"num_speculative_tokens\":3}", \
    "--attention-backend", "ROCM_RDNA_ATTN"]
