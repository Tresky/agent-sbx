# Odin, with wgpu-native, premake, SDL2, Lua and software Vulkan
#
# Settings, in a definition's [odin] table:
#   version          the Odin release (default dev-2026-12)
#   wgpu_version     the wgpu-native release (default v29.0.1.1)
#   premake_version  the premake release (default 5.0.0-beta8)
#
# wgpu_version must be the release that vendor/wgpu of that Odin binds to:
# BINDINGS_VERSION_STRING in vendor/wgpu/wgpu_native.odin. The library refuses
# another version at run time.
: "${SBX_ODIN_VERSION:=dev-2026-12}"
: "${SBX_ODIN_WGPU_VERSION:=v29.0.1.1}"
: "${SBX_ODIN_PREMAKE_VERSION:=5.0.0-beta8}"

step "odin apt packages"
apt-get install -y -q --no-install-recommends libsdl2-dev liblua5.4-dev \
  mesa-vulkan-drivers vulkan-tools libvulkan1

step "odin toolchain ($SBX_ODIN_VERSION, wgpu $SBX_ODIN_WGPU_VERSION)"
# The release layout has changed shape across versions, so the binary is
# located. From dev-2025-12 on, a release is a .tar.gz. Before, it was a .zip,
# which held a .tar.gz. A missing file (404) is not tried again, so the .zip
# of an older release follows at once.
tmp="$(mktemp -d)"
odin_url="https://github.com/odin-lang/Odin/releases/download/${SBX_ODIN_VERSION}/odin-linux-amd64-${SBX_ODIN_VERSION}"
mkdir -p "$tmp/x"
if wget -q --tries=5 --waitretry=5 --retry-connrefused "$odin_url.tar.gz" -O "$tmp/odin.tgz"; then
  tar -xzf "$tmp/odin.tgz" -C "$tmp/x"
else
  wget -q --tries=5 --waitretry=5 --retry-connrefused "$odin_url.zip" -O "$tmp/odin.zip"
  unzip -q "$tmp/odin.zip" -d "$tmp/x"
  for t in "$tmp"/x/*.tar.gz; do [[ -e "$t" ]] && tar -xzf "$t" -C "$tmp/x"; done
fi
odin_bin="$(find "$tmp/x" -type f -name odin | head -1)"
[[ -n "$odin_bin" ]]
rm -rf /opt/odin
mv "$(dirname "$odin_bin")" /opt/odin
chmod +x /opt/odin/odin
# stb and miniaudio ship prebuilt for darwin/wasm/windows only. A newer release
# builds them with a script, an older one with a Makefile.
for odin_lib in stb miniaudio; do
  if [[ -f "/opt/odin/vendor/$odin_lib/src/Makefile" ]]; then
    make -C "/opt/odin/vendor/$odin_lib/src"
  else
    sh "/opt/odin/vendor/$odin_lib/src/build_$odin_lib.sh"
  fi
done
[[ -f /opt/odin/vendor/stb/lib/stb_image.a && -f /opt/odin/vendor/miniaudio/lib/miniaudio.a ]]
wgpu_dir="/opt/odin/vendor/wgpu/lib/wgpu-linux-x86_64-release"
wget -q --tries=5 --waitretry=5 --retry-connrefused "https://github.com/gfx-rs/wgpu-native/releases/download/${SBX_ODIN_WGPU_VERSION}/wgpu-linux-x86_64-release.zip" -O "$tmp/wgpu.zip"
mkdir -p "$wgpu_dir"
unzip -q -o "$tmp/wgpu.zip" -d "$wgpu_dir"
[[ -f "$wgpu_dir/lib/libwgpu_native.a" ]]
# imgui.odin asks for -lc++ (a macOS name); g++ built the objects against
# libstdc++, so the alias names the runtime they actually reference.
triplet="$(gcc -print-multiarch)"
ln -sf "/usr/lib/$triplet/libstdc++.so.6" "/usr/lib/$triplet/libc++.so"
wget -q --tries=5 --waitretry=5 --retry-connrefused "https://github.com/premake/premake-core/releases/download/v${SBX_ODIN_PREMAKE_VERSION}/premake-${SBX_ODIN_PREMAKE_VERSION}-linux.tar.gz" -O "$tmp/premake.tgz"
tar -xzf "$tmp/premake.tgz" -C /usr/local/bin premake5
chmod +x /usr/local/bin/premake5
rm -rf "$tmp"
chown -R root:root /opt/odin
/opt/odin/odin version
CHECK_TOOLS+=" odin"
