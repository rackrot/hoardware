#!/usr/bin/env bash
# Open a pull request on the deploy repo that pins the released image in kustomization.yaml. Safe to re-run: it does
# nothing when the default branch already pins this tag and digest, or when the version's pull request exists (open or
# closed).
# Usage: promote.sh <deploy-repo-url> <image> <tag> <digest>   (needs GIT_TOKEN, TOKEN, API of the deploy repo and
# RELEASE_URL)
set -euo pipefail

url=$1 image=$2 tag=$3 digest=$4
: "${TOKEN:?set the repo secret RELEASE_TOKEN}"
[[ $digest == sha256:* ]] || { echo "Not a digest: '$digest'" >&2; exit 1; }

scripts=$(cd "$(dirname "$0")" && pwd)
gitx=$scripts/with-git-token.sh
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

"$gitx" git clone --quiet --depth 1 "$url" "$work"
cd "$work"
base=$(git symbolic-ref --short HEAD)
branch=promote/$tag
pin=$tag@$digest

# A re-run of an older release must not roll the deployment back.
pinned=$(sed -n "\#- name: $image\$#{n;s#.*newTag: \([^@]*\).*#\1#p}" kustomization.yaml)
if [[ $pinned != "$tag" && $(printf '%s\n' "$pinned" "$tag" | sort -V | tail -n1) == "$pinned" ]]; then
  echo "$base already pins the newer $pinned; not going back to $tag."
  exit 0
fi
# The newTag line right under the image's name; the rest of the file, comments included, stays as it is.
sed -i "\#- name: $image\$#{n;s#newTag: .*#newTag: $pin#}" kustomization.yaml
grep -qF "newTag: $pin" kustomization.yaml || { echo "No newTag for $image in kustomization.yaml." >&2; exit 1; }
if git diff --quiet; then echo "$base already pins $pin."; exit 0; fi

status=0
"$scripts/api.sh" GET "/pulls/$base/$branch" > /dev/null || status=$?
case "$status" in
  0) echo "The pull request for $tag already exists."; exit 0 ;;
  44) ;;
  *) exit "$status" ;;
esac

git switch --quiet -c "$branch"
git -c user.name="Forgejo Actions" -c user.email="actions@noreply.localhost" \
  commit --quiet -am "chore: deploy hoardware $tag"
# The branch belongs to this workflow: one left by a run that could not open the pull request is replaced.
"$gitx" git push --quiet --force origin "$branch"

payload=$(TITLE="chore: deploy hoardware $tag" HEAD_BRANCH="$branch" BASE="$base" IMAGE="$image@$digest" \
  node -p 'const e = process.env; JSON.stringify({title: e.TITLE, head: e.HEAD_BRANCH, base: e.BASE,
    body: `Release: ${e.RELEASE_URL}\n\nImage: \`${e.IMAGE}\`\n\nMerging deploys it through Argo CD.`})')
"$scripts/api.sh" POST /pulls "$payload" > /dev/null
echo "Opened the pull request for $tag."
