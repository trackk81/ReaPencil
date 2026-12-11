"""Verify or restore pinned AMD FSR dependencies and optional NVIDIA DLSS build/runtime files."""
import argparse
import hashlib
from pathlib import Path
import tempfile
from urllib.request import urlopen

COMMIT = '7539ae8b6568ad29ed78a753404351daf3b5cca7'  # AMD FSR SDK v2.4.0
UPSTREAM = f'https://raw.githubusercontent.com/GPUOpen-LibrariesAndSDKs/FidelityFX-SDK/{COMMIT}/Kits/FidelityFX/'
ROOT = Path(__file__).resolve().parents[1]
HEADERS = {
    'api/include/ffx_api.h': '4d9dcf243ef5efbf03340a02f16b51a22053243a22e8a9a0b3ce91c26982b4bf',
    'api/include/ffx_api_types.h': '53f07c113a9ba493f297656e4481b6539aed0afc9f3cc8da682aa477d270c46c',
    'api/include/dx12/ffx_api_dx12.h': 'c9afbc3c4c673723e9e5369a666f0ff54560543b5a93537f8ff453bf1c3bf530',
    'framegeneration/include/ffx_framegeneration.h': 'bc78a18aa95f5157b4699b0602700592b624788c5bc55d1762cb46a1b6557ca1',
    'framegeneration/include/ffx_framegeneration_api_types.h': '396596af3df63310674e8036abd2ad0fcd061e61334e7a2c76653a2be3c686b4',
    'upscalers/include/ffx_upscale.h': '13091e7fe5fd9c82b1fb7c044b9f08f664d9653f599d2ea500738709236fca4d',
}
BINARIES = {
    'amd_fidelityfx_upscaler_dx12.dll': 'aad4fccccb29084a655f9a4f9f613bd22c8c03fb4a0f8840148cc6543b4ccace',
    'amd_fidelityfx_framegeneration_dx12.dll': 'e6843252f58b0341a0d80f6a20bc0d840643ee95bc48c22cac08745344577bb6',
}
FILES = [(name, ROOT/'native'/'fsr_sdk'/name, digest) for name, digest in HEADERS.items()]
FILES += [('signedbin/'+name, ROOT/'plug-ins'/'2025'/name, digest) for name, digest in BINARIES.items()]
FILES += [('docs/license.md', ROOT/'THIRD_PARTY_LICENSES'/'amd-fsr-sdk-2.4.0'/'LICENSE.md',
           '32357259b965d6a8001e9e508ba60eda6034027c5923a7d226ffbaff813c2bfb')]

# NVIDIA DLSS SDK v310.9.16, the x64 release inputs used by the Maya plug-in.
DLSS_UPSTREAM = 'https://raw.githubusercontent.com/NVIDIA/DLSS/9981c6350dc58c0ce21f024fd65e31e851c31689/'
DLSS_HEADERS = {
    'nvsdk_ngx.h': 'dc38e7467cf415379c9d12ae1b6e4a494c453ed92720fb53e92aecb523e7b848',
    'nvsdk_ngx_defs.h': 'ea23f33497cd274860d1c25a97644fce807dcb0037c594547203343103fad03e',
    'nvsdk_ngx_defs_dlssd.h': '2e97fe1595b1334f71b51724f2cb67496e8c296a7a2eec5606da53055882e716',
    'nvsdk_ngx_helpers.h': '5bcbadfe7478b802cf6d3aca4dc5ddd7d0889b99726e69c63f9e9bd555f44471',
    'nvsdk_ngx_helpers_cuda.h': 'f2851a76107bdf4fbcb7b261f3c35573c312d8ecb4bc18fb02d9e2cec7705042',
    'nvsdk_ngx_helpers_d3d.h': 'ec75224f36ed6580baaf250fa83620405ad81a1d98c2c436654a0c9cf6a6b8ba',
    'nvsdk_ngx_helpers_dlssd_d3d.h': '6df9d02c6f47feee3afc8d12340a9f554a7ddce4ddacb1b6a13a42b26c2c6293',
    'nvsdk_ngx_loader.h': 'abdf5f66a692620538357d29fdf78e3e2a677ee8140b7a638962ecb766585e75',
    'nvsdk_ngx_params.h': '943bc8cc5cdae03b6303016fbad3183636f2335ae27a2d18776798c3b4efabbc',
    'nvsdk_ngx_params_dlssd.h': 'd41e3ba8f1d72583b55273092c99bf426dc4a0d46de827229e25d5b1325a370e',
    'nvsdk_ngx_standalone_common.h': '38413c3338b0aea0202c07da95d426bfee7080a42913823fa2d9dd585b087b53',
    'nvsdk_ngx_standalone_cuda.h': 'b23436ed5040051ac8e81554c9af080f2463c941435bbc3b82222e5431a09499',
}
DLSS_FILES = [('include/'+name, ROOT/'native'/'dlss'/'include'/name, sha) for name, sha in DLSS_HEADERS.items()]
DLSS_FILES.append(('lib/Windows_x86_64/x64/nvsdk_ngx_d.lib', ROOT/'native'/'dlss'/'lib'/'nvsdk_ngx_d.lib',
                   'bc43df9ec032004fde681d3e3afd01cde239e03a0125b822e88674c84287f99c'))
DLSS_BINARIES = {
    'nvngx_dlss.dll': 'd00b5b0ab29c3ca101b70c3a5ecb3a01b7ef33766a3383a28a18623083e6123e',
    'nvngx_dlssd.dll': 'b49435ae346f227feafe7bbe937d88277ea0ee7323975ec06488f377fdb46cee',
    'nvngx_dlssg.dll': '8d59d49b36410dd6b62fef2503a5871d347415bd85d943fa0848563a95dd50c7',
}
DLSS_FILES += [('lib/Windows_x86_64/rel/'+name, ROOT/'plug-ins'/'2025'/name, sha) for name, sha in DLSS_BINARIES.items()]


def digest(stream, output=None):
    checksum = hashlib.sha256()
    for data in iter(lambda: stream.read(1024*1024), b''):
        checksum.update(data)
        if output is not None:
            output.write(data)
    return checksum.hexdigest()


def verify_files(upstream, files, fetch_missing):
    for name, target, expected in files:
        if target.exists():
            with target.open('rb') as existing:
                actual = digest(existing)
            if actual != expected and upstream == DLSS_UPSTREAM and name.startswith('include/'):
                # Existing developer checkouts may contain Windows Git line endings.
                actual = hashlib.sha256(target.read_bytes().replace(b'\r\n', b'\n')).hexdigest()
            if actual != expected:
                raise SystemExit(f'Unexpected SHA-256 for {target}: {actual}')
        elif fetch_missing:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                temp_path = Path(out.name)
            try:
                with urlopen(upstream+name, timeout=90) as stream, temp_path.open('wb') as out:
                    actual = digest(stream, out)
                if actual != expected:
                    raise SystemExit(f'Unexpected download SHA-256 for {name}: {actual}')
                temp_path.replace(target)
            finally:
                temp_path.unlink(missing_ok=True)
        else:
            raise SystemExit(f'Missing {target}. Pass --fetch-missing to restore it.')
        print(f'{expected}  {target.relative_to(ROOT).as_posix()}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fetch-missing', action='store_true', help='Download absent files from the pinned vendor repositories.')
    parser.add_argument('--include-dlss', action='store_true', help='Also verify or restore NVIDIA DLSS dependencies.')
    args = parser.parse_args()
    verify_files(UPSTREAM, FILES, args.fetch_missing)
    if args.include_dlss:
        verify_files(DLSS_UPSTREAM, DLSS_FILES, args.fetch_missing)


if __name__ == '__main__':
    main()

