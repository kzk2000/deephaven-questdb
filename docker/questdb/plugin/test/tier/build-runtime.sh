#!/bin/bash
# build-runtime.sh <stock QuestDB runtime dir> <out dir> -- a QuestDB runtime with questdb-patches/
# applied, for running these tests outside Docker without Maven: clones the release tag, applies the
# patches, compiles only the files they touch against the stock runtime, and jlinks a new runtime.
# Needs git and JDK 25 (javac, jar, jlink, jimage) on PATH. The Docker image builds QuestDB properly.
set -euo pipefail
STOCK=$(cd "${1:?stock runtime dir, e.g. the questdb-10.2.0-rt-linux-x86-64 tarball root}" && pwd)
OUT=${2:?output dir}
VER=$(sed -n 's/^IMPLEMENTOR_VERSION=.*//; s/.*io.questdb@\([0-9.]*\).*/\1/p' <("$STOCK/bin/java" --list-modules) | head -1)
PATCHES=$(cd "$(dirname "$0")/../../../questdb-patches" && pwd)
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
git clone -q --depth 1 --branch "$VER" https://github.com/questdb/questdb.git "$T/q"
( cd "$T/q" && for p in "$PATCHES"/*.patch; do git apply --whitespace=nowarn "$p"; done )
# compile-time stand-in for org.jetbrains.annotations (CLASS retention, not needed at run time)
mkdir -p "$T/ann/org/jetbrains/annotations" "$T/annc"
for a in NotNull Nullable TestOnly; do
  echo "package org.jetbrains.annotations; public @interface $a { String value() default \"\"; }" > "$T/ann/org/jetbrains/annotations/$a.java"; done
echo 'module org.jetbrains.annotations { exports org.jetbrains.annotations; }' > "$T/ann/module-info.java"
# shellcheck disable=SC2046  # find output: source paths without spaces
javac -d "$T/annc" $(find "$T/ann" -name '*.java')
mkdir -p "$T/src" "$T/cls"
( cd "$T/q" && (git diff --name-only; git ls-files --others --exclude-standard) | sort -u | grep '\.java$' | grep -v module-info ) |
  while read -r f; do d="$T/src/${f#core/src/main/java/}"; mkdir -p "$(dirname "$d")"; cp "$T/q/$f" "$d"; done
# shellcheck disable=SC2046  # find output: source paths without spaces
javac --system "$STOCK" -p "$T/annc" --add-modules org.jetbrains.annotations --patch-module io.questdb="$T/src" \
  -implicit:none -nowarn -d "$T/cls" $(find "$T/src" -name '*.java')
jimage extract --dir "$T/ext" --include 'regex:/io.questdb/.*' "$STOCK/lib/modules"
mkdir "$T/mod" && cp -r "$T/ext/io.questdb/." "$T/mod/" && cp -r "$T/cls/." "$T/mod/" \
  && cp "$T/q/core/src/main/resources/function_list.txt" "$T/mod/"
javac --system "$STOCK" -p "$T/annc" --patch-module io.questdb="$T/mod" -d "$T/mi" "$T/q/core/src/main/java/module-info.java"
cp "$T/mi/module-info.class" "$T/mod/" && jar --create --file "$T/io.questdb.jar" -C "$T/mod" .
MODS=$(sed -n 's/^MODULES="\(.*\)"/\1/p' "$STOCK/release" | tr ' ' ',')
rm -rf "$OUT" && jlink --module-path "$T/io.questdb.jar" --add-modules "$MODS" --output "$OUT"
echo "patched QuestDB $VER runtime: $OUT"
