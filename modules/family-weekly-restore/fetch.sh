# The first container of the weekly test: puts the newest finished copy where the program reads it. The manifest (.json) is sent last, so a
# copy without one was never finished. It prints no name of a table and nothing out of the copy.
set -euo pipefail
mkdir -p "$WORK/copy" "$WORK/db"
# without any copy there are no Contents at all
# the last upload, whatever the names say of when
query='sort_by((Contents || `[]`)[?ends_with(Key, `".json"`)], &LastModified)[-1].Key'
newest=$(aws s3api list-objects-v2 --bucket "$BUCKET" --prefix dumps/ --output json --query "$query")
newest=${newest//\"/}
[[ $newest =~ ^dumps/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}\.json$ ]] || { echo "There is no finished copy to test" >&2; exit 1; }
for part in dump json; do
  aws s3 cp --only-show-errors "s3://$BUCKET/${newest%.json}.$part" "$WORK/copy/"
done
# the program's user in its image (postgres), which is never root
chown -R "$OWNER" "$WORK/copy" "$WORK/db"
chmod 700 "$WORK/copy" "$WORK/db"
echo "Fetched ${newest#dumps/}"
