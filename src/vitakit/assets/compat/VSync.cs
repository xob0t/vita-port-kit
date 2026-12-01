using UnityEngine;

// The game's vsync on the PS Vita. A game that sets QualitySettings.vSyncCount from its options (0 unless the
// player turns vsync on) runs its intro and loading screens at 90-120 fps there, drawing frames the screen never
// shows. Every write of vSyncCount in the game's code goes through Set (the rewriter's vsync pass), which keeps 1
// there; elsewhere the game's value stands.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class VSync
    {
        public static void Set(int count)
        {
            QualitySettings.vSyncCount = Application.platform == RuntimePlatform.PSP2 ? 1 : count;
        }
    }
}
