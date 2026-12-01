using System.Collections.Generic;
using UnityEngine;

// Sprites faded all the way out aren't drawn. A game that fades its sprites by their colour alone leaves one at
// alpha 0 enabled, and the GPU still blends every one of its pixels (a full-screen fade sprite left at alpha 0 is a
// whole screen of blending each frame for nothing; KIT_COVER, compat/Diag.cs). Each sprite the game fades is watched
// (Watch, called by the rewriter's sprite fade pass at the start of the game's fade methods); just before a camera
// culls, the watched ones at alpha 0 are switched off, and right after it renders they are switched on again, so the
// game never sees a change (and a colour it sets directly still counts).
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Fades
    {
        static readonly HashSet<SpriteRenderer> watched = new HashSet<SpriteRenderer>();
        static readonly List<SpriteRenderer> switchedOff = new List<SpriteRenderer>();
        static readonly List<SpriteRenderer> gone = new List<SpriteRenderer>();
        static bool hooked;

        public static void Watch(SpriteRenderer renderer)
        {
            if (renderer == null || !watched.Add(renderer) || hooked) return;
            Camera.onPreCull += SwitchOff;
            Camera.onPostRender += SwitchOn;
            hooked = true;
        }

        static void SwitchOff(Camera camera)
        {
            foreach (SpriteRenderer renderer in watched)
            {
                if (renderer == null)
                    gone.Add(renderer);  // destroyed
                else if (renderer.enabled && renderer.color.a <= 0f)
                {
                    renderer.enabled = false;
                    switchedOff.Add(renderer);
                }
            }
            foreach (SpriteRenderer renderer in gone) watched.Remove(renderer);
            gone.Clear();
        }

        static void SwitchOn(Camera camera)
        {
            foreach (SpriteRenderer renderer in switchedOff)
                if (renderer != null) renderer.enabled = true;
            switchedOff.Clear();
        }
    }
}
