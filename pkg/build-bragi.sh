#!/bin/sh
# Builds the wheels of bragi-quantum, which is not on PyPI, from the commit uv.lock pins, for
# the packages to install and the release to ship: from the repo root, with git able to read
# bragi-quantum's repository, `pkg/build-bragi.sh <requirements> <out>`, <requirements> being
# what `uv export` writes with the bragi extra.

set -e

requirements=$1
out=$2
source=build/bragi-source

pin=$(sed -n 's/^bragi-quantum @ git+\([^ ;]*\).*/\1/p' "$requirements")
[ -n "$pin" ] || {
	echo "$requirements has no bragi-quantum from git" >&2
	exit 1
}

rm -rf "$source" "$out"
git init -q "$source"
git -C "$source" fetch -q --depth 1 "${pin%@*}" "${pin##*@}"
git -C "$source" checkout -q FETCH_HEAD
for package in $(sed -n 's/^\(bragi-[a-z]*\) @ .*/\1/p' "$requirements"); do
	uv build --wheel --package "$package" --out-dir "$out" "$source" >/dev/null
done
