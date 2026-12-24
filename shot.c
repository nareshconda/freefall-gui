/* ffgui-shot X Y W H: a screenshot of that part of the desktop, straight from KWin.
 * Raw pixels go to stdout; "width height stride format" goes to stderr.
 * Unlike running Spectacle, this never gets in the way of your own screenshots. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <systemd/sd-bus.h>

int main(int argc, char **argv) {
    if (argc != 5) return 2;
    sd_bus *bus = NULL;
    sd_bus_error err = SD_BUS_ERROR_NULL;
    sd_bus_message *m = NULL, *reply = NULL;
    int r = sd_bus_open_user(&bus);
    if (r >= 0) r = sd_bus_message_new_method_call(bus, &m, "org.kde.KWin.ScreenShot2", "/org/kde/KWin/ScreenShot2",
                                                   "org.kde.KWin.ScreenShot2", "CaptureArea");
    if (r >= 0) r = sd_bus_message_append(m, "iiuua{sv}h", atoi(argv[1]), atoi(argv[2]), (unsigned)atoi(argv[3]),
                                          (unsigned)atoi(argv[4]), 1, "include-cursor", "b", 0, STDOUT_FILENO);
    if (r >= 0) r = sd_bus_call(bus, m, 10 * 1000000ULL, &err, &reply);
    if (r < 0) {
        fprintf(stderr, "error %s\n", err.message ? err.message : strerror(-r));
        return 1;
    }
    unsigned width = 0, height = 0, stride = 0, format = 0;
    r = sd_bus_message_enter_container(reply, 'a', "{sv}");
    while (r > 0 && (r = sd_bus_message_enter_container(reply, 'e', "sv")) > 0) {
        const char *key;
        sd_bus_message_read(reply, "s", &key);
        unsigned *to = !strcmp(key, "width") ? &width : !strcmp(key, "height") ? &height
                     : !strcmp(key, "stride") ? &stride : !strcmp(key, "format") ? &format : NULL;
        if (to) sd_bus_message_read(reply, "v", "u", to);
        else sd_bus_message_skip(reply, "v");
        r = sd_bus_message_exit_container(reply);
    }
    fprintf(stderr, "%u %u %u %u\n", width, height, stride, format);
    return width && height ? 0 : 1;
}
