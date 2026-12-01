using UnityEngine;

// What Rewired's InputManager.DetectPlatform stores (the rewriter's Rewired platform pass): a game's Windows build
// says Windows and Mono whatever it runs on. Also which prompts a game starts with. Values are Rewired's enums
// (Rewired.Platforms.Platform, ScriptingBackend); KitCompat doesn't reference Rewired.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class RewiredPlatform
    {
        const int PSVita = 14, IL2CPP = 2;

        public static int Platform(int built)
        {
            return Application.platform == RuntimePlatform.PSP2 ? PSVita : built;
        }

        public static int ScriptingBackend(int built)
        {
            return Application.platform == RuntimePlatform.PSP2 ? IL2CPP : built;
        }

        // A game's "keyboard prompts" flag's initial value: a game that starts with keyboard prompts until a pad
        // button goes down; the PS Vita has only its pad.
        public static bool StartsWithKeyboard(bool built)
        {
            return Application.platform != RuntimePlatform.PSP2 && built;
        }
    }
}
