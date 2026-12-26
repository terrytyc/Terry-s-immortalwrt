// SPDX-License-Identifier: GPL-2.0-only
// Included only in the router's apk-tools commit.c, after distribution patches.
// Use the same database, trust checks and solver for dry runs, LuCI and CLI.
#include <ctype.h>

static struct apk_dependency *pw_dep(struct apk_dependency_array *world, const char *name)
{
	struct apk_dependency *found = NULL;
	apk_array_foreach(dep, world) {
		if (strcmp(dep->name->name, name)) continue;
		if (found || dep->repository_tag || dep->broken) return NULL;
		found = dep;
	}
	return found;
}

static bool pw_match(struct apk_package *main, struct apk_package *zh)
{
	apk_blob_t base, rev;
	int dots = 0;
	if (!apk_blob_split(*main->version, APK_BLOB_STRLIT("-r"), &base, &rev) ||
	    !rev.len || !base.len || apk_blob_compare(base, *zh->version)) return false;
	for (long i = 0; i < base.len; i++) {
		if (isdigit((unsigned char)base.ptr[i])) continue;
		if (base.ptr[i] != '.' || !i || base.ptr[i-1] == '.' || i+1 == base.len) return false;
		dots++;
	}
	for (long i = 0; i < rev.len; i++)
		if (!isdigit((unsigned char)rev.ptr[i])) return false;
	return dots == 2;
}

// The signed passwall_luci index publishes one build of each name. Never
// substitute a same-version build from the distribution's LuCI repository.
static unsigned int pw_repo(struct apk_database *db)
{
	static const char index[] __attribute__((used)) = "@PASSWALL_INDEX@";
	apk_db_foreach_repository(r, db) {
		if (!apk_blob_compare(r->url_index, APK_BLOB_STRLIT(index)))
			return BIT(r - db->repos) & db->available_repos;
	}
	return 0;
}

static struct apk_package *pw_candidate(struct apk_name *name, unsigned int repo)
{
	struct apk_package *found = NULL;
	apk_array_foreach(p, name->providers) {
		struct apk_package *pkg = p->pkg;
		if (pkg->name != name || !(pkg->repos & repo)) continue;
		if (found || pkg->uninstallable || !pkg->arch ||
		    apk_blob_compare(*pkg->arch, APK_BLOB_STRLIT("noarch"))) return NULL;
		found = pkg;
	}
	return found;
}

static const char *const pw_names[] = {"luci-app-passwall", "luci-i18n-passwall-zh-cn"};

// After interactive confirmation, fetch both archives before changing either
// package. Respect no-cache, simulations and apk's native full predownload.
static int pw_precache(struct apk_database *db, struct apk_changeset *changes,
		       struct apk_dependency_array *world)
{
	if (db->cache_fd < 0 || (db->ctx->flags & (APK_SIMULATE | APK_NO_CACHE)) ||
	    (db->ctx->cache_predownload && apk_db_cache_active(db))) return 0;
	unsigned int repo = pw_repo(db);
	if (!repo || (repo & db->local_repos)) return 0;
	struct apk_package *pair[2];
	for (int i = 0; i < 2; i++) {
		struct apk_dependency *pin = pw_dep(world, pw_names[i]);
		if (!pin || pin->op != APK_VERSION_EQUAL) return 0;
		pair[i] = pw_candidate(pin->name, repo);
		if (!pair[i] || !apk_dep_is_materialized(pin, pair[i])) return 0;
	}
	struct apk_changeset subset = {0};
	apk_change_array_init(&subset.changes);
	apk_array_foreach(change, changes->changes) {
		if (change->new_pkg == pair[0] || change->new_pkg == pair[1])
			apk_change_array_add(&subset.changes, *change);
	}
	int result = apk_solver_precache_changeset(db, &subset, true);
	apk_change_array_free(&subset.changes);
	return result;
}

// apk_solver_solve consumes per-package flags. Keep explicit selections
// (including --ignore) for a retry without an unsatisfiable optional pair.
struct pw_flags {
	struct apk_package *pkg;
	unsigned short flags, inherit;
};
APK_ARRAY(pw_flags_array, struct pw_flags);

static int pw_save_flags(apk_hash_item item, void *ctx)
{
	struct apk_package *pkg = item;
	if (pkg->ss.solver_flags || pkg->ss.solver_flags_inheritable)
		pw_flags_array_add(ctx, (struct pw_flags) {
			pkg, pkg->ss.solver_flags, pkg->ss.solver_flags_inheritable
		});
	return 0;
}

static bool pw_solve_pair(struct apk_database *db, unsigned short flags,
			  struct apk_dependency_array *world, struct apk_changeset *changes)
{
	struct apk_dependency *pin[2];
	struct apk_package *installed[2], *next[2];
	struct pw_flags_array *saved;
	struct apk_dependency_array *trial;

	// Opt in only for the two installed, matching version pins. Leave
	// removals, local archives, explicit version choices and other tags alone.
	for (int i = 0; i < 2; i++) {
		struct apk_dependency *old = pw_dep(db->world, pw_names[i]);
		pin[i] = pw_dep(world, pw_names[i]);
		if (!old || !pin[i] || old->op != APK_VERSION_EQUAL) return false;
		installed[i] = apk_pkg_get_installed(old->name);
		if (!installed[i] || !apk_dep_is_materialized(old, installed[i])) return false;
		if (pin[i]->op != APK_DEPMASK_ANY &&
		    (pin[i]->op != APK_VERSION_EQUAL || !apk_dep_is_materialized(pin[i], installed[i]) ||
		     (world != db->world && (installed[i]->ss.solver_flags_inheritable & APK_SOLVERF_UPGRADE))))
			return false;
	}
	if (!pw_match(installed[0], installed[1])) return false;
	for (int i = 0; i < 2; i++) {
		// A bare "apk add [--upgrade] name" would otherwise drop one pin.
		if (pin[i]->op == APK_DEPMASK_ANY) *pin[i] = *pw_dep(db->world, pw_names[i]);
	}
	unsigned int requested = flags | installed[0]->ss.solver_flags | installed[1]->ss.solver_flags;
	if (!(requested & APK_SOLVERF_UPGRADE) || (requested & APK_SOLVERF_INSTALLED) ||
	    (db->ctx->force & APK_FORCE_BROKEN_WORLD)) return false;

	unsigned int repo = pw_repo(db);
	if (!repo) return false;
	for (int i = 0; i < 2; i++) {
		next[i] = pw_candidate(pin[i]->name, repo);
		if (!next[i]) return false;
	}
	if (!pw_match(next[0], next[1]) ||
	    apk_pkg_version_compare(next[0], installed[0]) != APK_VERSION_GREATER ||
	    apk_pkg_version_compare(next[1], installed[1]) == APK_VERSION_LESS) return false;

	apk_dependency_array_init(&trial);
	apk_dependency_array_copy(&trial, world);
	for (int i = 0; i < 2; i++)
		apk_dep_from_pkg(pw_dep(trial, pw_names[i]), db, next[i]);

	pw_flags_array_init(&saved);
	apk_hash_foreach(&db->available.packages, pw_save_flags, &saved);
	int err = apk_solver_solve(db, flags, trial, changes);
	if (err) {
		apk_array_foreach(s, saved) {
			s->pkg->ss.solver_flags = s->flags;
			s->pkg->ss.solver_flags_inheritable = s->inherit;
		}
		apk_change_array_free(&changes->changes);
		*changes = (struct apk_changeset){0};
		apk_change_array_init(&changes->changes);
	} else {
		// Keep native sorting and layer choices, but persist readable versions.
		for (int i = 0; i < 2; i++) {
			struct apk_dependency *dep = pw_dep(trial, pw_names[i]);
			dep->op = APK_VERSION_EQUAL;
			dep->version = next[i]->version;
		}
		memcpy(world->item, trial->item, apk_array_len(trial) * sizeof(*trial->item));
	}
	apk_dependency_array_free(&trial);
	pw_flags_array_free(&saved);
	return !err;
}
