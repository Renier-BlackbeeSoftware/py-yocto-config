This item bbmenu, is meant to be a python wrapper over yocto/ bitbake based
projects

It adds the feature to have a tui based program to make image configuration and
image creation easier.

IT DOES NOT. I repeat DOES NOT. Edit files at all.

Instead it gives the commands and edits needed to make said changes to the
project in such a way that it gets applied via bitbake!

In this case it makes project management easier in general.

One exception: your package changes can be stored in a single small file,
changes.json, in the directory you start bbmenu from (or --changes FILE):

    {"images": {"fwimage": {"remove": ["..."], "add": ["..."]}}}

It is read at startup and applied on top of the local.conf block, and it is only
written when you choose `f` in the quit prompt (y quit, n stay, f save + quit) or press
`w` (never in --image-recipe / --new-image mode). Other images' entries are left untouched, and a file that
cannot be parsed is never overwritten. `o` re-imports it, and --no-changes
neither reads nor writes it.

Caches live in ~/.cache/bbmenu/ (shared SUMMARY/DESCRIPTION per build dir, and
dependencies per build dir + image); --refresh rebuilds the image one,
--refresh-all both.
