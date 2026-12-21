#!/bin/bash
# Fail if vendor/TD-derived files or content are in a revision range or the index.
# usage: check-no-vendor.sh [<rev-range>... |--staged]   (default: --staged)
#        check-no-vendor.sh --selftest
# rc 0 = clean, rc 1 = hits (listed on stdout), rc 2 = usage/git error.
set -u

PATH_RE='(\.bba$|\.bin$|decrypted|(^|/)eagle_macro\.v$|(^|/)td503/|(^|/)TD_5\.0\.3|_NL/|\.upp$)'
LINE_RE='decrypted|TD_5\.0\.3_28716'

check() {
    local paths diff hits=0
    # The guard and .gitignore name the forbidden patterns themselves.
    local excl=(-- . ':(exclude).gitignore' ':(exclude)scripts/check-no-vendor.sh')
    if [ "${1:---staged}" = "--staged" ]; then
        paths=$(git diff --cached --name-only --diff-filter=AMCR) || return 2
        diff=$(git diff --cached -U0 --no-color "${excl[@]}") || return 2
    else
        git rev-list -n1 "$@" >/dev/null || return 2
        paths=$(git log --format= --name-only --diff-filter=AMCR "$@" | sort -u) || return 2
        diff=$(git log --format= -p -U0 --no-color "$@" "${excl[@]}") || return 2
    fi
    local p
    p=$(printf '%s\n' "$paths" | grep -E "$PATH_RE")
    if [ -n "$p" ]; then
        echo "check-no-vendor: forbidden paths:"
        printf '%s\n' "$p" | sed 's/^/  /'
        hits=1
    fi
    local l
    l=$(printf '%s\n' "$diff" | grep -E '^\+' | grep -vE '^\+\+\+ ' | grep -E "$LINE_RE" | cut -c1-160)
    if [ -n "$l" ]; then
        echo "check-no-vendor: forbidden content in added lines:"
        printf '%s\n' "$l" | sed 's/^/  /'
        hits=1
    fi
    return $hits
}

selftest() {
    local self t rc
    self=$(readlink -f "$0")
    t=$(mktemp -d) || exit 2
    cd "$t" || exit 2
    git init -q -b main .
    git config user.name selftest; git config user.email selftest@example.invalid
    echo "module m; endmodule" > ok.v
    git add ok.v; git commit -q -m "clean"
    local base; base=$(git rev-parse HEAD)
    echo "module m2; endmodule" > ok2.v
    git add ok2.v; git commit -q -m "clean 2"
    "$self" "$base..HEAD" >/dev/null; rc=$?
    [ $rc -eq 0 ] && echo "PASS: clean range rc=0" || { echo "FAIL: clean range rc=$rc (want 0)"; exit 1; }
    echo x > chip.bba; echo "// TD_5.0.3_28716" > note.txt
    git add chip.bba note.txt; git commit -q -m "bad"
    echo "--- guard output for the bad range:"
    "$self" "$base..HEAD"; rc=$?
    [ $rc -eq 1 ] && echo "PASS(expected FAIL): bad range rc=1" || { echo "FAIL: bad range rc=$rc (want 1)"; exit 1; }
    cd / && rm -r "$t"
    echo "selftest ok"
}

case "${1:-}" in
    --selftest) selftest ;;
    -h|--help) sed -n '2,5p' "$0" ;;
    *) check "$@" ;;
esac
