#!/usr/bin/env python3
"""Build MU300 call-audio modules matching dikeckaan/mu300-linux v2026.12.21.1 (kernel 6.18.67).

Unlike the older 6.18.54 sound-disabled kernel kit, v2026.12.21.1 ships:
  CONFIG_SOUND=y, CONFIG_SND=y, CONFIG_SND_TIMER=m, CONFIG_SND_PCM=m, CONFIG_SND_HWDEP=m,
  CONFIG_DMA_ENGINE=y, CONFIG_DMA_OF=y, CONFIG_MODVERSIONS=n
So we only compile the missing pieces:
  1. snd-pcm-dmaengine.ko, snd-compress.ko, snd-soc-core.ko (from Linux 6.18.67 source)
  2. The 19 Unisoc call-audio/DMA/codec/card modules (from native/mu300-audio/vendor/sprd_audio)
"""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]

# Only enable the configs that are NOT already set in kit-6.18/build/.config.
EXTRA_OPTIONS = {
    'SND_DMAENGINE_PCM': 'm',
    'SND_COMPRESS_OFFLOAD': 'm',
    'SND_SOC': 'm',
    'SND_SOC_COMPRESS': 'y',
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path: Path, data):
    raw = data.encode() if isinstance(data, str) else data
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kit', type=Path, required=True, help='Path to kit-6.18/build')
    parser.add_argument('--linux-src', type=Path, required=True, help='Path to linux-6.18.67 source')
    parser.add_argument('--modem-src', type=Path, required=True, help='Path to mu300-linux/upstream/modules/sprd_modem')
    parser.add_argument('--stage', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--kit-label', default='', help='Optional label recorded in BUILD.json')
    args = parser.parse_args()

    kit = args.kit.resolve()
    linux_src = args.linux_src.resolve()
    modem_src = args.modem_src.resolve()
    stage = args.stage.resolve()
    out_tar = args.out.resolve()
    stage.mkdir(parents=True, exist_ok=True)

    uts = (kit / 'include/generated/utsrelease.h').read_text()
    m = re.fullmatch(r'#define UTS_RELEASE "([^"]+)"\s*', uts)
    if not m:
        raise ValueError(f'Bad utsrelease.h: {uts!r}')
    krel = m.group(1)
    print(f'Target kernel release: {krel}', flush=True)

    cfg = (kit / '.config').read_text()
    for need in ('CONFIG_SOUND=y', 'CONFIG_SND=y', 'CONFIG_DMA_ENGINE=y', 'CONFIG_DMA_OF=y'):
        if need not in cfg.splitlines():
            raise ValueError(f'Expected {need} in kit .config')

    # Guard against accidental redefinition warnings/errors.
    plugin_cfg = ''.join(
        f'#ifndef CONFIG_{k}{"_MODULE" if v == "m" else ""}\n'
        f'#define CONFIG_{k}{"_MODULE" if v == "m" else ""} 1\n'
        f'#endif\n'
        for k, v in EXTRA_OPTIONS.items()
    )
    write(stage / 'plugin-config.h', plugin_cfg)

    import platform
    env = ['ARCH=arm64', '-j4'] if platform.machine() == 'aarch64' else ['ARCH=arm64', 'CROSS_COMPILE=aarch64-linux-gnu-', '-j4']

    def kmake(folder: Path, *extra):
        btf_flag = [] if (kit / 'vmlinux').is_file() else ['PAHOLE=true']
        cmd = ['make', '-C', str(kit), f'M={folder}', *env, *btf_flag, *extra, 'modules']
        print('RUN:', ' '.join(cmd), flush=True)
        subprocess.run(cmd, check=True)

    # 1. Build missing ALSA/ASoC core modules from matching Linux 6.18.67 source
    core = stage / 'core'
    core.mkdir(parents=True, exist_ok=True)
    for rel in ('sound/core/pcm_dmaengine.c', 'sound/core/compress_offload.c'):
        write(core / Path(rel).relative_to('sound'), (linux_src / rel).read_bytes())
    for p in sorted((linux_src / 'sound/soc').iterdir()):
        if p.is_file() and (p.suffix in ('.c', '.h') or p.name == 'Makefile'):
            data = p.read_bytes()
            if p.name == 'Makefile':
                lines = [
                    line for line in data.decode().splitlines()
                    if not line.startswith('obj-$(CONFIG_SND_SOC)') or 'snd-soc-core.o' in line
                ]
                data = ('\n'.join(lines) + '\n').encode()
            write(core / 'soc' / p.name, data)

    write(
        core / 'Makefile',
        'subdir-ccflags-y := -include $(src)/../plugin-config.h\n'
        'obj-m += snd-pcm-dmaengine.o snd-compress.o soc/\n'
        'snd-pcm-dmaengine-y := core/pcm_dmaengine.o\n'
        'snd-compress-y := core/compress_offload.o\n',
    )
    kmake(core, *[f'CONFIG_{k}={v}' for k, v in EXTRA_OPTIONS.items()])

    # 2. Copy vendor sprd_audio + kinclude shims (includes wcn_bsp/kinclude/mu300_compat.h)
    vendor = ROOT / 'native/mu300-audio/vendor'
    for p in sorted(vendor.rglob('*')):
        if p.is_file():
            write(stage / p.relative_to(vendor), p.read_bytes())

    # 3. Build sprd_modem into stage/sprd_modem so ../wcn_bsp/kinclude resolves cleanly
    modem_stage = stage / 'sprd_modem'
    shutil.copytree(modem_src, modem_stage, dirs_exist_ok=True)
    kmake(modem_stage)
    modem_symvers = modem_stage / 'Module.symvers'
    if not modem_symvers.is_file():
        raise ValueError('sprd_modem Module.symvers was not generated')

    # Provide virt-dma helpers and dmaengine.h from Linux 6.18.67 source
    for name in ('virt-dma.c', 'virt-dma.h', 'dmaengine.h'):
        write(stage / 'sprd_audio/dma' / name, (linux_src / 'drivers/dma' / name).read_bytes())

    kbuild = (vendor / 'sprd_audio/Kbuild').read_text()
    kbuild = kbuild.replace(
        '-DCONFIG_SND_SOC_UNISOC_CODEC_UMP9620',
        '-include $(src)/../plugin-config.h -DCONFIG_SND_SOC_UNISOC_CODEC_UMP9620',
    )
    write(stage / 'sprd_audio/Kbuild', kbuild)

    # Linux 7.x moved IIO consumer helpers into the IIO_CONSUMER module namespace.
    major = int(krel.split('.', 1)[0])
    if major >= 7:
        hs = stage / 'sprd_audio/sprd/codec/sprd/ump9620/codec/sprd-headset-ump9620.c'
        if hs.is_file():
            txt = hs.read_text()
            if 'IIO_CONSUMER' not in txt:
                hs.write_text(txt + '\nMODULE_IMPORT_NS("IIO_CONSUMER");\n')

    kmake(
        stage / 'sprd_audio',
        f'KBUILD_EXTRA_SYMBOLS={core / "Module.symvers"} {modem_symvers}',
    )

    # 4. Collect modules in modules.order and validate vermagic & deps
    allowed_external = {
        'snd', 'snd_pcm', 'snd_timer', 'snd_hwdep', 'soundcore',
        'sipc_core', 'sprd_modem', 'sprd_power_manager',
    }
    # Check kit symvers for any in-tree symbols (none show up in modinfo depends if built-in)
    details = {}
    module_paths = []
    for folder in (core, stage / 'sprd_audio'):
        for row in (folder / 'modules.order').read_text().splitlines():
            rel = Path(row)
            if rel.is_absolute() or '..' in rel.parts:
                raise ValueError(f'Unsafe modules.order entry: {row}')
            ko = folder / rel.with_suffix('.ko')
            if not ko.is_file():
                raise ValueError(f'Missing built module: {ko}')
            module_paths.append(ko)

    for ko in sorted(module_paths):
        def field(name):
            return subprocess.check_output(['modinfo', '-F', name, str(ko)], text=True).strip()
        name = field('name')
        vermagic = field('vermagic')
        if vermagic.split()[0] != krel:
            raise ValueError(f'{ko.name}: vermagic {vermagic!r} != {krel!r}')
        deps = [d.replace('-', '_') for d in field('depends').split(',') if d]
        details[name] = {
            'file': 'modules/' + ko.name,
            'src_path': str(ko),
            'sha256': sha(ko),
            'vermagic': vermagic,
            'depends': deps,
        }

    external = set()
    for name, row in details.items():
        for dep in row['depends']:
            if dep not in details:
                if dep not in allowed_external:
                    print(f'WARN: external dep {dep} (required by {name})', flush=True)
                external.add(dep)

    remaining = dict(details)
    order = []
    while remaining:
        ready = sorted(
            n for n, row in remaining.items()
            if all(d in order or d in external for d in row['depends'])
        )
        if not ready:
            raise ValueError(f'Dependency cycle: {remaining.keys()}')
        for n in ready:
            order.append(n)
            del remaining[n]

    build_json = {
        'format': 1,
        'kernel_release': krel,
        'kernel_kit': args.kit_label or f'dikeckaan/mu300-linux v2026.12.21.1 mu300-kernel-kit ({krel})',
        'config_sound_builtin': True,
        'dma_engine_builtin': True,
        'load_order': order,
        'external_dependencies': sorted(external),
        'modules': {
            n: {k: v for k, v in row.items() if k != 'src_path'}
            for n, row in details.items()
        },
        'module_only': True,
        'hardware_validated': False,
    }

    out_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_tar, 'w:gz') as tar:
        def add_bytes(arcname: str, raw: bytes, mode=0o644):
            ti = tarfile.TarInfo(arcname)
            ti.size = len(raw)
            ti.mode = mode
            ti.mtime = 315619200
            tar.addfile(ti, io.BytesIO(raw))

        add_bytes('BUILD.json', (json.dumps(build_json, indent=2) + '\n').encode())
        for n, row in sorted(details.items()):
            add_bytes(row['file'], Path(row['src_path']).read_bytes())

    print(f'DONE: {out_tar} ({out_tar.stat().st_size} bytes, {len(details)} modules)', flush=True)
    print('EXTERNAL_DEPS:', sorted(external), flush=True)
    print('LOAD_ORDER:', order, flush=True)


if __name__ == '__main__':
    main()
