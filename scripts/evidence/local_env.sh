# 本地验证用工具链环境（评测容器/Docker 内若已有系统 g++/cmake 则直接使用）。
# 仅在本机缺少系统编译器时，启用解包到 ~/toolchain-native 的 Debian GCC-12。
if command -v g++ >/dev/null 2>&1 && command -v cmake >/dev/null 2>&1 && command -v make >/dev/null 2>&1; then
  :
else
  TN=/home/node/toolchain-native/usr
  if [ -x "$TN/bin/g++-12" ]; then
    export PATH="$HOME/toolchain/bin:$TN/bin:$HOME/.local/bin:$PATH"
    export LD_LIBRARY_PATH="$TN/lib/x86_64-linux-gnu:$TN/lib/gcc/x86_64-linux-gnu/12:$TN/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
  fi
  [ -x "$HOME/.local/bin/cmake" ] && export PATH="$HOME/.local/bin:$PATH"
fi
