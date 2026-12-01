using System.Collections;

// A game's analytics, which would send a device ID and the build version to the developer's stats server at every
// start. The port's players never contact it (the PS Vita has no use for it, and test players shouldn't report as the
// game): the rewriter's analytics pass makes the login coroutines this empty one, so the game stays logged out and
// skips every report.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Offline
    {
        public static IEnumerator Nothing()
        {
            yield break;
        }
    }
}
