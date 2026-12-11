#!/usr/bin/env python3

# Copyright 2026 Open Navigation LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Hardware platform detection and GPU metrics for the robotics workload benchmark."""

import glob
import os
import shutil
import signal
import subprocess
import threading
import time


def detect_platform():
    """Detect the hardware platform. Returns one of:
    'jetson_orin', 'jetson_thor', 'amd_strix_halo', 'intel_robinson_bay', 'unknown'."""
    # Check for Jetson via device-tree model
    try:
        with open('/proc/device-tree/model', 'r') as f:
            model = f.read().lower()
        if 'jetson' in model or 'tegra' in model:
            # Thor uses tegra264 SoC, Orin uses tegra234
            if 'thor' in model or 'tegra264' in model:
                return 'jetson_thor'
            return 'jetson_orin'
    except (FileNotFoundError, PermissionError):
        pass

    # Fallback Jetson check
    if os.path.exists('/etc/nv_tegra_release'):
        return 'jetson_orin'

    # Check for Intel or AMD CPU
    try:
        with open('/proc/cpuinfo', 'r') as f:
            cpuinfo = f.read()
        if 'GenuineIntel' in cpuinfo:
            return 'intel_robinson_bay'
        if 'AuthenticAMD' in cpuinfo or 'AMD' in cpuinfo:
            return 'amd_strix_halo'
    except (FileNotFoundError, PermissionError):
        pass

    return 'unknown'


# Hardware profiles: steady-state CPU utilization per sensor instance,
# expressed as a fraction of one CPU core (e.g., 0.15 = 15% of one core).
HARDWARE_PROFILES = {
    'jetson_orin': {
        'lidar_3d': 0.67,
        'lidar_2d': 0.12,
        'rgbd_camera': 1.55,
    },
    'jetson_thor': {
        'lidar_3d': 0.22,
        'lidar_2d': 0.04,
        'rgbd_camera': 1.30,
    },
    'amd_strix_halo': {
        'lidar_3d': 0.16, 
        'lidar_2d': 0.014,
        'rgbd_camera': 0.52,
    },
}


class GpuMetrics:
    """Base GPU metrics collector (no-op for unknown platforms)."""

    def __init__(self):
        self._warnings_issued = set()

    def _read_sysfs(self, path, cast=int):
        """Read a single value from a sysfs file. Returns None on failure."""
        try:
            with open(path, 'r') as f:
                return cast(f.read().strip())
        except (FileNotFoundError, PermissionError, ValueError, TypeError, OSError) as e:
            key = path
            if key not in self._warnings_issued:
                self._warnings_issued.add(key)
                print(f'Warning: cannot read {path}: {e}')
            return None

    def _find_sysfs(self, pattern):
        """Return the first match for a glob pattern, or None."""
        matches = sorted(glob.glob(pattern))
        return matches[0] if matches else None

    def collect(self):
        """Return a dict of GPU metrics. Override in subclasses."""
        return {}

    def close(self):
        """Release any helper processes. Override in subclasses that need it."""
        pass


class AmdGpuMetrics(GpuMetrics):
    """Collect GPU metrics for AMD GPUs via amdgpu sysfs."""

    def __init__(self):
        super().__init__()
        # Locate the amdgpu device directory
        self._dev = self._find_sysfs('/sys/class/drm/card*/device/gpu_busy_percent')
        if self._dev:
            self._dev = os.path.dirname(self._dev)
        else:
            # Try to find any amdgpu device
            vendor_paths = glob.glob('/sys/class/drm/card*/device/vendor')
            for vp in sorted(vendor_paths):
                try:
                    with open(vp, 'r') as f:
                        if f.read().strip() == '0x1002':
                            self._dev = os.path.dirname(vp)
                            break
                except (OSError, ValueError):
                    continue
            if not self._dev:
                print('Warning: no AMD GPU device found in sysfs')

        # Locate hwmon directory for temperature and power
        self._hwmon = None
        if self._dev:
            hwmon_match = self._find_sysfs(os.path.join(self._dev, 'hwmon', 'hwmon*'))
            if hwmon_match:
                self._hwmon = hwmon_match

    def collect(self):
        metrics = {}
        if not self._dev:
            return metrics

        # GPU utilization
        val = self._read_sysfs(os.path.join(self._dev, 'gpu_busy_percent'))
        if val is not None:
            metrics['gpu_util'] = val

        # VRAM usage
        vram_used = self._read_sysfs(os.path.join(self._dev, 'mem_info_vram_used'))
        if vram_used is not None:
            metrics['gpu_mem_used_mb'] = round(vram_used / (1024 * 1024), 1)

        vram_total = self._read_sysfs(os.path.join(self._dev, 'mem_info_vram_total'))
        if vram_total is not None:
            metrics['gpu_mem_total_mb'] = round(vram_total / (1024 * 1024), 1)

        # GPU clock (parse active frequency marked with *)
        gpu_clock = self._read_gpu_clock()
        if gpu_clock is not None:
            metrics['gpu_clock_mhz'] = gpu_clock

        # GPU temperature and power from hwmon
        if self._hwmon:
            # Temperature - edge temp is typically temp1
            temp = self._read_sysfs(os.path.join(self._hwmon, 'temp1_input'))
            if temp is not None:
                metrics['gpu_temp'] = round(temp / 1000.0, 1)

            # Power (average, in microwatts)
            power = self._read_sysfs(os.path.join(self._hwmon, 'power1_average'))
            if power is not None:
                metrics['gpu_power_w'] = round(power / 1_000_000.0, 2)

        # Video codec engine utilization
        vcn = self._read_sysfs(os.path.join(self._dev, 'vcn_busy_percent'))
        if vcn is not None:
            metrics['vcn_util'] = vcn

        # Memory clock
        mem_clock = self._read_dpm_clock('pp_dpm_mclk')
        if mem_clock is not None:
            metrics['gpu_mem_clock_mhz'] = mem_clock

        # Memory controller utilization and bandwidth
        mem_busy_path = os.path.join(self._dev, 'mem_busy_percent')
        mem_busy = self._read_sysfs(mem_busy_path) if os.path.exists(mem_busy_path) else None
        if mem_busy is not None:
            metrics['mem_busy_percent'] = mem_busy
            # AMD Strix Halo: LPDDR5X-7500 with 256-bit bus = ~120 GB/s theoretical max
            metrics['mem_bandwidth_gbps'] = round((mem_busy / 100.0) * 120.0, 2)

        # NPU (XDNA) - best effort
        npu_metrics = self._read_npu()
        metrics.update(npu_metrics)

        return metrics

    def _read_dpm_clock(self, filename):
        """Parse a pp_dpm_*clk file to find the active clock frequency."""
        path = os.path.join(self._dev, filename)
        try:
            with open(path, 'r') as f:
                for line in f:
                    if '*' in line:
                        parts = line.split()
                        for part in parts:
                            part_lower = part.lower().rstrip('*')
                            if 'mhz' in part_lower:
                                return int(part_lower.replace('mhz', ''))
        except (FileNotFoundError, PermissionError, ValueError, OSError):
            pass
        return None

    def _read_gpu_clock(self):
        """Parse pp_dpm_sclk to find the active GPU clock frequency."""
        return self._read_dpm_clock('pp_dpm_sclk')

    def _read_npu(self):
        """Attempt to read AMD XDNA NPU metrics."""
        metrics = {}
        # Check for accel devices
        accel_path = self._find_sysfs('/sys/class/accel/accel*')
        if not accel_path:
            return metrics
        # Try to read NPU status if available
        status_path = os.path.join(accel_path, 'device', 'npu_busy_percent')
        if not os.path.exists(status_path):
            return metrics
        val = self._read_sysfs(status_path)
        if val is not None:
            metrics['npu_util'] = val
        return metrics


class JetsonGpuMetrics(GpuMetrics):
    """Collect GPU metrics for NVIDIA Jetson (Orin / Thor) via sysfs."""

    def __init__(self, variant='jetson_orin'):
        super().__init__()
        self._variant = variant

        # GPU load path - varies by Jetson generation and JetPack version
        # Orin (tegra234): /sys/devices/platform/17000000.ga10b/load
        # Thor (tegra264): discrete GPU over PCIe, no sysfs load file;
        #                   fall back to nvidia-smi
        self._gpu_load_path = None
        self._nvml_handle = None
        load_candidates = glob.glob('/sys/devices/platform/17000000.ga10b/load')
        load_candidates += glob.glob('/sys/devices/platform/*.gpu/load')
        load_candidates += glob.glob('/sys/devices/platform/bus@0/17000000.gpu/load')
        load_candidates += glob.glob('/sys/devices/platform/bus@0/*.gpu/load')
        load_candidates += glob.glob('/sys/devices/gpu.0/load')
        for candidate in sorted(load_candidates):
            if os.path.exists(candidate):
                self._gpu_load_path = candidate
                break
        if not self._gpu_load_path:
            try:
                import pynvml
                pynvml.nvmlInit()
                self._nvml_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            except Exception:
                pass

        # GPU frequency path
        # Orin: /sys/devices/platform/17000000.ga10b/devfreq/17000000.ga10b/cur_freq
        # Thor: /sys/class/devfreq/gpu-gpc-0/cur_freq (dual clock domains)
        self._gpu_freq_path = None
        self._gpu_freq_paths = []
        freq_candidates = glob.glob(
            '/sys/devices/platform/17000000.ga10b/devfreq/*/cur_freq')
        freq_candidates += glob.glob('/sys/devices/platform/*.gpu/devfreq/*/cur_freq')
        freq_candidates += glob.glob(
            '/sys/devices/platform/bus@0/17000000.gpu/devfreq/*/cur_freq')
        freq_candidates += glob.glob(
            '/sys/devices/platform/bus@0/*.gpu/devfreq/*/cur_freq')
        freq_candidates += glob.glob('/sys/class/devfreq/gpu-gpc-*/cur_freq')
        freq_candidates += glob.glob('/sys/class/devfreq/gpu-nvd-*/cur_freq')
        freq_candidates += glob.glob('/sys/devices/gpu.0/devfreq/*/cur_freq')
        if freq_candidates:
            self._gpu_freq_paths = sorted(freq_candidates)
            self._gpu_freq_path = self._gpu_freq_paths[0]

        # devfreq trans_stat for accurate GPU utilization on Orin.
        # The load file is a cached point-in-time snapshot that misses bursty
        # workloads. trans_stat tracks cumulative time at each frequency,
        # allowing utilization to be derived from deltas between samples.
        self._trans_stat_path = None
        self._prev_trans_stat = None
        if self._gpu_load_path and self._gpu_freq_path:
            ts_path = os.path.join(
                os.path.dirname(self._gpu_freq_path), 'trans_stat')
            if os.path.exists(ts_path):
                self._trans_stat_path = ts_path
                self._prev_trans_stat = self._parse_trans_stat()

        # GPU temperature - find thermal zone for GPU
        self._gpu_temp_path = None
        thermal_zones = glob.glob('/sys/class/thermal/thermal_zone*/type')
        for tz in sorted(thermal_zones):
            try:
                with open(tz, 'r') as f:
                    zone_type = f.read().strip().lower()
                if 'gpu' in zone_type:
                    self._gpu_temp_path = os.path.join(
                        os.path.dirname(tz), 'temp')
                    break
            except (OSError, ValueError):
                continue

        # Power monitoring paths (INA3221 sensors)
        self._power_paths = self._find_power_paths()

        # EMC (memory controller) frequency
        self._emc_freq_path = None
        emc_candidates = glob.glob('/sys/kernel/debug/bpmp/debug/clk/emc/rate')
        emc_candidates += glob.glob('/sys/devices/platform/*/devfreq/*/cur_freq')
        for candidate in emc_candidates:
            if 'emc' in candidate.lower():
                self._emc_freq_path = candidate
                break

        # EMC utilization (memory controller activity)
        self._emc_util_path = None
        emc_util_candidates = [
            '/sys/kernel/actmon_avg_activity/mc_all',
            '/sys/devices/platform/actmon_avg_activity/mc_all',
        ]
        emc_util_candidates += glob.glob(
            '/sys/devices/platform/*/actmon_avg_activity/mc_all')
        for candidate in emc_util_candidates:
            if os.path.exists(candidate):
                self._emc_util_path = candidate
                break

        # Theoretical max memory bandwidth by platform
        self._mem_bw_max_gbps = 204.8 if variant == 'jetson_orin' else 273.0

    def _parse_trans_stat(self):
        """Parse devfreq trans_stat into {freq_hz: time_ms} dict."""
        if not self._trans_stat_path:
            return None
        try:
            with open(self._trans_stat_path, 'r') as f:
                lines = f.readlines()
        except (OSError, ValueError):
            return None
        result = {}
        for line in lines:
            line = line.strip().lstrip('*').strip()
            # Lines: "306000000:  0  0  0  ... 1638884"
            # Last column is total time_ms at this frequency
            if ':' not in line or 'From' in line or 'Total' in line:
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                freq = int(parts[0].rstrip(':'))
                time_ms = int(parts[-1])
                result[freq] = time_ms
            except (ValueError, IndexError):
                continue
        return result if result else None

    def _query_nvml(self):
        """Query GPU utilization via NVML (fallback for Thor)."""
        metrics = {}
        if not self._nvml_handle:
            return metrics
        try:
            import pynvml
            util = pynvml.nvmlDeviceGetUtilizationRates(self._nvml_handle)
            metrics['gpu_util'] = float(util.gpu)
            metrics['gpu_mem_util'] = float(util.memory)
        except Exception:
            pass
        return metrics

    def _find_power_paths(self):
        """Find INA3221 or other power monitoring sysfs paths.

        Returns a dict of {label: path} for power*_input files,
        or a list of (label, voltage_path, current_path) tuples if
        only voltage/current are available (e.g. Orin INA3221).
        """
        power_paths = {}

        # Try hwmon-based power readings (common on newer Jetson BSPs)
        for hwmon_dir in sorted(glob.glob('/sys/class/hwmon/hwmon*')):
            name_path = os.path.join(hwmon_dir, 'name')
            try:
                with open(name_path, 'r') as f:
                    name = f.read().strip()
            except (OSError, ValueError):
                continue
            if 'ina' in name.lower() or 'power' in name.lower():
                # Look for power inputs
                for power_file in sorted(glob.glob(
                        os.path.join(hwmon_dir, 'power*_input'))):
                    label_file = power_file.replace('_input', '_label')
                    label = 'unknown'
                    try:
                        with open(label_file, 'r') as f:
                            label = f.read().strip()
                    except (OSError, ValueError):
                        pass
                    # Some sensors (e.g. INA238 on Thor) have a device-level
                    # label file instead of per-channel power*_label
                    if label == 'unknown':
                        device_label = os.path.join(hwmon_dir, 'label')
                        try:
                            with open(device_label, 'r') as f:
                                label = f.read().strip()
                        except (OSError, ValueError):
                            pass
                    power_paths[label] = power_file

        # Fallback: INA3221 via i2c
        if not power_paths:
            for power_file in sorted(glob.glob(
                    '/sys/bus/i2c/drivers/ina3221/*/hwmon/hwmon*/power*_input')):
                label_file = power_file.replace('_input', '_label')
                label = 'unknown'
                try:
                    with open(label_file, 'r') as f:
                        label = f.read().strip()
                except (OSError, ValueError):
                    pass
                power_paths[label] = power_file

        # Also collect voltage x current pairs for per-rail breakdown
        # (e.g. Orin INA3221 without power*_input, or Thor INA3221
        # alongside a separate INA238 total power sensor)
        self._power_vi_pairs = []
        for hwmon_dir in sorted(glob.glob('/sys/class/hwmon/hwmon*')):
            name_path = os.path.join(hwmon_dir, 'name')
            try:
                with open(name_path, 'r') as f:
                    name = f.read().strip()
            except (OSError, ValueError):
                continue
            if 'ina' not in name.lower():
                continue
            # INA3221 has 3 channels: in1/curr1, in2/curr2, in3/curr3
            for ch in range(1, 4):
                v_path = os.path.join(hwmon_dir, f'in{ch}_input')
                i_path = os.path.join(hwmon_dir, f'curr{ch}_input')
                label_path = os.path.join(hwmon_dir, f'in{ch}_label')
                if not (os.path.exists(v_path) and os.path.exists(i_path)):
                    continue
                label = 'unknown'
                try:
                    with open(label_path, 'r') as f:
                        label = f.read().strip()
                except (OSError, ValueError):
                    pass
                if label == 'unknown':
                    continue
                self._power_vi_pairs.append((label, v_path, i_path))

        return power_paths

    def collect(self):
        metrics = {}

        # GPU utilization
        if self._gpu_load_path:
            if self._trans_stat_path:
                # Derive utilization from devfreq trans_stat (cumulative time
                # at each frequency). The sysfs load file is a cached snapshot
                # that misses bursty sub-ms workloads; trans_stat is immune.
                curr = self._parse_trans_stat()
                if curr and self._prev_trans_stat:
                    idle_freq = min(curr.keys())
                    total_delta = 0
                    active_delta = 0
                    weighted_freq = 0
                    for freq, t in curr.items():
                        dt = t - self._prev_trans_stat.get(freq, 0)
                        if dt > 0:
                            total_delta += dt
                            if freq != idle_freq:
                                active_delta += dt
                            weighted_freq += freq * dt
                    if total_delta > 0:
                        metrics['gpu_util'] = round(
                            active_delta / total_delta * 100, 1)
                        metrics['gpu_clock_mhz'] = round(
                            weighted_freq / total_delta / 1_000_000, 1)
                    else:
                        # No transitions — GPU fully idle at lowest freq
                        metrics['gpu_util'] = 0.0
                        metrics['gpu_clock_mhz'] = round(
                            idle_freq / 1_000_000, 1)
                self._prev_trans_stat = curr
            # Fallback to instantaneous load file if trans_stat unavailable
            if 'gpu_util' not in metrics:
                val = self._read_sysfs(self._gpu_load_path)
                if val is not None:
                    metrics['gpu_util'] = round(val / 10.0, 1)
        elif self._nvml_handle:
            metrics.update(self._query_nvml())

        # GPU frequency (in Hz, convert to MHz)
        # Thor has dual clock domains (gpc + nvd), report all found
        if 'gpu_clock_mhz' not in metrics and self._gpu_freq_path:
            val = self._read_sysfs(self._gpu_freq_path)
            if val is not None:
                metrics['gpu_clock_mhz'] = round(val / 1_000_000, 1)
        if len(self._gpu_freq_paths) > 1:
            for i, path in enumerate(self._gpu_freq_paths[1:], 1):
                val = self._read_sysfs(path)
                if val is not None:
                    metrics[f'gpu_clock_{i}_mhz'] = round(val / 1_000_000, 1)

        # GPU temperature (in millidegrees C)
        if self._gpu_temp_path:
            val = self._read_sysfs(self._gpu_temp_path)
            if val is not None:
                metrics['gpu_temp'] = round(val / 1000.0, 1)

        # Power readings
        total_power_mw = 0
        has_power = False
        if self._power_paths:
            # Direct power*_input files (e.g. Thor INA238)
            # hwmon power*_input values are in microwatts (uW)
            for label, path in self._power_paths.items():
                val = self._read_sysfs(path)
                if val is not None:
                    val_mw = val / 1000.0
                    key = f'power_{label.lower().replace(" ", "_")}_mw'
                    metrics[key] = round(val_mw, 1)
                    if any(kw in label.lower() for kw in ['total', 'vdd', 'sys', 'vin', 'unknown']):
                        total_power_mw += val_mw
                        has_power = True
        if hasattr(self, '_power_vi_pairs') and self._power_vi_pairs:
            # Compute power from voltage x current (e.g. Orin INA3221)
            # Voltage in mV, current in mA -> power in mW = (mV * mA) / 1000
            # When direct power readings already provide board total (e.g. Thor
            # INA238), only log per-rail breakdown without double-counting.
            vi_counts_toward_total = not has_power
            for label, v_path, i_path in self._power_vi_pairs:
                voltage = self._read_sysfs(v_path)
                current = self._read_sysfs(i_path)
                if voltage is not None and current is not None:
                    power_mw = round(voltage * current / 1000.0, 1)
                    key = f'power_{label.lower().replace(" ", "_")}_mw'
                    metrics[key] = power_mw
                    if vi_counts_toward_total and any(
                            kw in label.lower()
                            for kw in ['total', 'vdd', 'sys', 'vin']):
                        total_power_mw += power_mw
                        has_power = True
        if has_power:
            metrics['board_power_w'] = round(total_power_mw / 1000.0, 2)

        # EMC frequency
        if self._emc_freq_path:
            val = self._read_sysfs(self._emc_freq_path)
            if val is not None:
                metrics['emc_freq_mhz'] = round(val / 1_000_000, 1)

        # Memory controller utilization and estimated bandwidth
        if self._emc_util_path:
            val = self._read_sysfs(self._emc_util_path)
            if val is not None:
                # Value is 0-1000, divide by 10 for percentage
                mem_busy = round(val / 10.0, 1)
                metrics['mem_busy_percent'] = mem_busy
                metrics['mem_bandwidth_gbps'] = round(
                    (mem_busy / 100.0) * self._mem_bw_max_gbps, 2)

        return metrics


class IntelGpuMetrics(GpuMetrics):
    """Collect GPU, memory and power metrics for Intel Robinson Bay (xe iGPU).

    Requires root (the capture runs through a sudoers rule, see the platform
    setup docs): the xe engine and uncore IMC perf PMUs, RAPL energy counters,
    the graphics power-plane MSR, other processes' DRM fdinfo, and debugfs.

    Sources were chosen by validating each against a known generated load:
      gpu_util           xe PMU engine-active/total ticks (CCS, RCS). The RC6
                         idle residency is not used: the GPU runtime keeps the
                         GPU awake while a client is loaded, reading ~100% idle.
      mem_bandwidth_gbps uncore IMC free-running data_read + data_write. A
                         measured DRAM figure, including GPU traffic.
      gpu_power_w        RAPL package-0 (whole SoC, CPU + GPU), matching AMD's
                         gpu_power_w (amdgpu power1_average is SoC on APUs).
      gpu_gfx_power_w    MSR_PP1_ENERGY_STATUS, the graphics power plane only.
      gpu_alloc_mb       Sum of xe fdinfo drm-total-* over all GPU clients.

    gpu_mem_used_mb / gpu_mem_total_mb are deliberately not reported. GPU memory
    is system RAM here, so like Jetson the analysis falls back to ram_* for
    memory headroom. To keep ram_* honest the driver's TTM page pool, which
    holds freed GPU pages that psutil still counts as used, is drained once at
    startup so every run starts from the same baseline.
    """

    # Peak DRAM bandwidth measured on Robinson Bay with a GPU stream-copy kernel
    # over incompressible data. Used to express mem_bandwidth_gbps as a percent.
    PEAK_MEM_BW_GBPS = 125.0
    ENGINE_CLASSES = {'rcs': 0, 'ccs': 4}
    MSR_RAPL_POWER_UNIT = 0x606
    MSR_PP1_ENERGY_STATUS = 0x641
    TTM_POOL = '/sys/kernel/debug/ttm/page_pool'
    TTM_POOL_SHRINK = '/sys/kernel/debug/ttm/page_pool_shrink'

    def __init__(self):
        super().__init__()
        self._perf = None
        self._perf_latest = {}
        self._perf_lock = threading.Lock()
        self._prev = None

        # Locate the xe device and its primary GT
        self._dev = None
        for drv in sorted(glob.glob('/sys/class/drm/card*/device/driver')):
            if os.path.basename(os.path.realpath(drv)) == 'xe':
                self._dev = os.path.dirname(drv)
                break
        if not self._dev:
            print('Warning: no Intel xe GPU device found in sysfs')
        self._gt = os.path.join(self._dev, 'tile0', 'gt0') if self._dev else None

        # RAPL powercap zones by name, with wrap range. psys is skipped: on this
        # platform it reads ~3 W under full load, which is not plausible.
        self._rapl = {}
        for zone in sorted(glob.glob('/sys/class/powercap/intel-rapl:*')):
            name = self._read_sysfs(os.path.join(zone, 'name'), cast=str)
            max_range = self._read_sysfs(os.path.join(zone, 'max_energy_range_uj'))
            if name in ('package-0', 'core', 'dram') and max_range and name not in self._rapl:
                self._rapl[name] = (os.path.join(zone, 'energy_uj'), max_range)

        self._energy_unit_uj = self._init_msr()
        npu = self._find_sysfs('/sys/class/accel/accel*/device/npu_busy_time_us')
        self._npu_busy_path = npu
        self._drm_fds = []
        self._drm_fds_scanned = 0.0

        self._drain_ttm_pool()
        self._start_perf()

    def _init_msr(self):
        """Energy unit (uJ) for the graphics power-plane MSR, loading msr if needed."""
        if not os.path.exists('/dev/cpu/0/msr'):
            subprocess.run(['modprobe', 'msr'], capture_output=True)
        try:
            unit = self._read_msr(self.MSR_RAPL_POWER_UNIT)
            return 1e6 / (1 << ((unit >> 8) & 0x1f))
        except OSError as e:
            print(f'Warning: cannot read MSRs (gpu_gfx_power_w unavailable): {e}')
            return None

    @staticmethod
    def _read_msr(reg):
        with open('/dev/cpu/0/msr', 'rb') as f:
            f.seek(reg)
            return int.from_bytes(f.read(8), 'little')

    def _ttm_pool_mb(self):
        """Pages held in the TTM page pool, in MB."""
        try:
            with open(self.TTM_POOL, 'r') as f:
                for line in f:
                    if line.startswith('total'):
                        pages = int(line.split(':')[1].split()[0])
                        return round(pages * os.sysconf('SC_PAGE_SIZE') / (1024 * 1024), 1)
        except (OSError, ValueError, IndexError):
            pass
        return None

    def _drain_ttm_pool(self):
        """Release freed GPU pages still pooled by the driver (counted as used RAM)."""
        before = self._ttm_pool_mb()
        if before is None:
            print(f'Warning: cannot read {self.TTM_POOL}; TTM page pool not drained')
            return
        # Each read of page_pool_shrink frees one batch; repeat until empty
        for i in range(20000):
            try:
                with open(self.TTM_POOL_SHRINK, 'r') as f:
                    f.read()
            except OSError as e:
                print(f'Warning: cannot shrink TTM page pool: {e}')
                break
            if i % 500 == 499 and (self._ttm_pool_mb() or 0) < 100:
                break
        print(f'Drained TTM page pool: {before} MB -> {self._ttm_pool_mb()} MB')

    def _start_perf(self):
        """Start one long-running `perf stat -I 1000` for GPU engines and IMC."""
        events = {}
        if self._dev:
            pmu = 'xe_' + os.path.basename(os.path.realpath(self._dev)).replace(':', '_')
            if os.path.isdir(f'/sys/bus/event_source/devices/{pmu}'):
                engines = os.listdir(os.path.join(self._gt, 'engines'))
                for eng, cls in self.ENGINE_CLASSES.items():
                    if eng in engines:
                        cfg = f'gt=0,engine_class={cls},engine_instance=0'
                        events[f'{eng}_active'] = f'{pmu}/engine-active-ticks,{cfg}/'
                        events[f'{eng}_total'] = f'{pmu}/engine-total-ticks,{cfg}/'
        for imc in sorted(glob.glob('/sys/bus/event_source/devices/uncore_imc_free_running_*')):
            idx = imc.rsplit('_', 1)[1]
            name = os.path.basename(imc)
            events[f'imc{idx}_read'] = f'{name}/data_read/'
            events[f'imc{idx}_write'] = f'{name}/data_write/'
        perf = shutil.which('perf')
        if not events or not perf:
            print('Warning: perf or PMUs unavailable; gpu_util and mem_bandwidth_gbps disabled')
            return
        self._perf_events = {v: k for k, v in events.items()}
        try:
            self._perf = subprocess.Popen(
                [perf, 'stat', '-a', '-I', '1000', '-x', ';', '-e', ','.join(events.values())],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                preexec_fn=_die_with_parent)
        except OSError as e:
            print(f'Warning: cannot start perf: {e}')
            return
        threading.Thread(target=self._read_perf, daemon=True).start()

    def _read_perf(self):
        """Keep the most recent complete perf interval (values in MiB or ticks)."""
        interval, current = None, {}
        for line in self._perf.stderr:
            parts = line.strip().split(';')
            if len(parts) < 4 or parts[0].startswith('#'):
                if 'not supported' in line or 'Permission' in line or 'Error' in line:
                    print(f'Warning: perf: {line.strip()}')
                continue
            if parts[0] != interval:
                interval, current = parts[0], {}
            key = self._perf_events.get(parts[3])
            try:
                current[key] = float(parts[1])
            except ValueError:
                continue
            # Publish as soon as the interval is complete, not when the next one starts
            if len(current) == len(self._perf_events):
                with self._perf_lock:
                    self._perf_latest = dict(current)

    def _scan_drm_fds(self):
        """Find fdinfo paths of open DRM file descriptors across all processes."""
        fds = []
        for fd in glob.glob('/proc/[0-9]*/fd/*'):
            try:
                if os.readlink(fd).startswith('/dev/dri/'):
                    fds.append(fd.replace('/fd/', '/fdinfo/'))
            except OSError:
                continue
        self._drm_fds = fds
        self._drm_fds_scanned = time.monotonic()

    def _gpu_alloc_mb(self):
        """Sum xe fdinfo drm-total-* memory over every GPU client."""
        # A full /proc fd scan is costly with many ROS processes; rescan every 10s
        if time.monotonic() - self._drm_fds_scanned > 10.0:
            self._scan_drm_fds()
        units = {'KiB': 1 / 1024, 'MiB': 1, 'GiB': 1024}
        total_mb, seen, found = 0.0, set(), False
        for path in self._drm_fds:
            try:
                with open(path, 'r') as f:
                    info = dict(l.split(':\t', 1) for l in f.read().splitlines() if ':\t' in l)
            except OSError:
                continue
            client = info.get('drm-client-id')
            if info.get('drm-driver') != 'xe' or client in seen:
                continue
            seen.add(client)
            found = True
            for key, val in info.items():
                # drm-total-<region> is memory; drm-total-cycles-<engine> is a GPU timestamp
                if key.startswith('drm-total-') and not key.startswith('drm-total-cycles-'):
                    num, *unit = val.split()
                    total_mb += int(num) * units.get(unit[0] if unit else 'KiB', 1 / 1024)
        return round(total_mb, 1) if found else 0.0

    def _sample_counters(self):
        sample = {'t': time.monotonic()}
        for name, (path, _) in self._rapl.items():
            sample[f'rapl_{name}'] = self._read_sysfs(path)
        if self._energy_unit_uj is not None:
            try:
                raw = self._read_msr(self.MSR_PP1_ENERGY_STATUS) & 0xffffffff
                sample['gfx_uj'] = raw * self._energy_unit_uj
            except OSError:
                sample['gfx_uj'] = None
        if self._npu_busy_path:
            sample['npu_us'] = self._read_sysfs(self._npu_busy_path)
        return sample

    def collect(self):
        metrics = {}
        if self._gt:
            val = self._read_sysfs(os.path.join(self._gt, 'freq0', 'act_freq'))
            if val is not None:
                metrics['gpu_clock_mhz'] = val
            val = self._read_sysfs(os.path.join(self._gt, 'freq0', 'throttle', 'status'))
            if val is not None:
                metrics['gpu_throttle'] = val

        # GPU engine busy and DRAM bandwidth from the latest complete perf interval
        with self._perf_lock:
            perf = dict(self._perf_latest)
        if perf:
            utils = {}
            for eng in self.ENGINE_CLASSES:
                total = perf.get(f'{eng}_total')
                if total:
                    utils[eng] = round(perf.get(f'{eng}_active', 0) / total * 100, 1)
                    metrics[f'gpu_util_{eng}'] = utils[eng]
            if utils:
                # Busiest engine: SYCL/OpenCL compute runs on CCS, Vulkan may use RCS
                metrics['gpu_util'] = max(utils.values())
            mib = 1024 * 1024 / 1e9
            read = sum(v for k, v in perf.items() if k.endswith('_read')) * mib
            write = sum(v for k, v in perf.items() if k.endswith('_write')) * mib
            metrics['mem_read_gbps'] = round(read, 2)
            metrics['mem_write_gbps'] = round(write, 2)
            metrics['mem_bandwidth_gbps'] = round(read + write, 2)
            metrics['mem_busy_percent'] = round((read + write) / self.PEAK_MEM_BW_GBPS * 100, 1)

        # Energy counters -> average power over the interval since the last sample
        curr = self._sample_counters()
        prev, self._prev = self._prev, curr
        if prev:
            dt = curr['t'] - prev['t']
            for name, (_, max_range) in self._rapl.items():
                a, b = prev.get(f'rapl_{name}'), curr.get(f'rapl_{name}')
                if a is not None and b is not None and dt > 0:
                    watts = ((b - a) if b >= a else (b + max_range - a)) / dt / 1e6
                    key = 'gpu_power_w' if name == 'package-0' else f'power_{name}_w'
                    metrics[key] = round(watts, 2)
            a, b = prev.get('gfx_uj'), curr.get('gfx_uj')
            if a is not None and b is not None and dt > 0:
                wrap = (1 << 32) * self._energy_unit_uj
                metrics['gpu_gfx_power_w'] = round(((b - a) if b >= a else (b + wrap - a)) / dt / 1e6, 2)
            a, b = prev.get('npu_us'), curr.get('npu_us')
            if a is not None and b is not None and dt > 0:
                metrics['npu_util'] = round((b - a) / (dt * 1e6) * 100, 1)

        metrics['gpu_alloc_mb'] = self._gpu_alloc_mb()
        pool = self._ttm_pool_mb()
        if pool is not None:
            metrics['gpu_pool_mb'] = pool
        return metrics

    def close(self):
        if self._perf and self._perf.poll() is None:
            self._perf.terminate()
            try:
                self._perf.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._perf.kill()


def _die_with_parent():
    """Child preexec: receive SIGTERM if the capture process dies (prctl PR_SET_PDEATHSIG)."""
    try:
        import ctypes
        ctypes.CDLL('libc.so.6', use_errno=True).prctl(1, signal.SIGTERM)
    except OSError:
        pass


if __name__ == '__main__':
    print(detect_platform())
