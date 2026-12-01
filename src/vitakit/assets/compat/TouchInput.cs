using UnityEngine;

// The touch screen as the game sees it. A game with touch controls for phones and tablets switches to them at a
// touch (touch button prompts, an on-screen stick). The PS Vita is played with its buttons, so there the game sees no
// touch screen: no touches, and touch unsupported. The rewriter's touch pass has the game's reads of Input.touchCount
// and Input.touchSupported go through Count and Supported.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class TouchInput
    {
        public static int Count()
        {
            return KitFlags.Vita ? 0 : Input.touchCount;
        }

        public static bool Supported()
        {
            return !KitFlags.Vita && Input.touchSupported;
        }
    }
}
