# Intel Robinson Bay AI workload profile.
VLM_EXTRA_RUN_ARGS=(
    --cap-add=SYS_PTRACE
    --device=/dev/dri
    --security-opt seccomp=unconfined
    --group-add "$(getent group video | cut -d: -f3)"
    --group-add "$(getent group render | cut -d: -f3)"
    --volume "$HOME/llamacpp_cache/huggingface:/root/.cache/huggingface"
    --env LLAMA_ARG_OFFLINE=1
    # FOR VULKAN
    # --env VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/intel_icd.json
    # --env LLAMA_ARG_DEVICE=Vulkan0
)
