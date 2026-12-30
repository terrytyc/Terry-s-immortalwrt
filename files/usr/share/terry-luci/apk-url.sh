				case "$ipkg_bin:$action:$1" in
					apk:add:*://*)
						pkmcmd="$cmd add [URL]"
						(
							# apk add only recognises an existing local file.
							[ "$#" -eq 1 ] || { echo "Expected a single APK URL" >&2; exit 1; }
							case "$1" in
								https://*) redirects='=https' ;;
								http://*) redirects='=http,https' ;;
								*) echo "Only HTTP and HTTPS APK URLs are supported" >&2; exit 1 ;;
							esac
							dir=$(mktemp -d /tmp/luci-apk.XXXXXX) || exit 1
							file="$dir/package.apk"
							trap 'rm -f "$file"; rmdir "$dir"' EXIT
							trap 'exit 1' HUP INT TERM
							curl -q -fsSL --globoff --disallow-username-in-url \
								--proto '=http,https' --proto-redir "$redirects" \
								--connect-timeout 10 --max-time 90 --max-redirs 8 \
								--max-filesize 134217728 -o "$file" -- "$1" || exit 1
							apk verify "$file" || { echo "APK verification failed" >&2; exit 1; }
							$cmd add "$file"
						)
						;;
					*) $cmd $action "$@" ;;
				esac </dev/null >/tmp/ipkg.out 2>/tmp/ipkg.err
