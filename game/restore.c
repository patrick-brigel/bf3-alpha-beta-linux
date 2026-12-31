/* Restore the first minimised window, once, then exit.
 *
 * Started for a server, the Open Beta minimises itself and waits for Windows
 * to bring it back.  wine 11 never does, so the game would sit there in the
 * match as a bare titlebar. */
#include <windows.h>

static BOOL CALLBACK restore(HWND window, LPARAM done)
{
    if (!IsIconic(window)) return TRUE;
    PostMessageA(window, WM_SYSCOMMAND, SC_RESTORE, 0);
    *(BOOL *)done = TRUE;
    return FALSE;
}

int main(void)
{
    BOOL done = FALSE;
    for (int i = 0; i < 600 && !done; i++) {    /* two minutes */
        Sleep(200);
        EnumWindows(restore, (LPARAM)&done);
    }
    return !done;
}
