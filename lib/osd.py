# -*- coding: utf-8 -*-
"""On-screen message for the excursion card (Python 2.6, PyGTK).

    osd.py <message-file>

Shows the text of <message-file> (first line = title, rest = body) in the middle of the
front display, re-reads it every 300 ms, keeps itself on top, and exits when the file
is gone or its first line is QUIT.
"""
import sys
import gtk
import gobject
import glib

path = sys.argv[1]
win = gtk.Window(gtk.WINDOW_POPUP)
win.set_default_size(900, 150)
win.move(190, 250)                      # front display is 1280x720 at the top-left of the X screen
win.modify_bg(gtk.STATE_NORMAL, gtk.gdk.Color(0x1818, 0x1e1e, 0x2424))
box = gtk.VBox(False, 8)
box.set_border_width(16)
win.add(box)
title = gtk.Label()
body = gtk.Label()
body.set_line_wrap(True)
body.set_size_request(860, -1)
box.pack_start(title, False, False, 0)
box.pack_start(body, False, False, 0)
last = [None]


def tick():
    try:
        f = open(path)
        text = f.read()
        f.close()
    except IOError:
        gtk.main_quit()
        return False
    lines = text.strip().split('\n')
    if not lines or lines[0].strip() == 'QUIT':
        gtk.main_quit()
        return False
    if text != last[0]:
        last[0] = text
        title.set_markup('<span size="x-large" color="#00E5FF"><b>%s</b></span>' % glib.markup_escape_text(lines[0]))
        body.set_markup('<span size="large" color="#FFFFFF">%s</span>' % glib.markup_escape_text('\n'.join(lines[1:])))
        win.show_all()
    if win.window:
        win.window.raise_()
    return True


tick()
gobject.timeout_add(300, tick)
gtk.main()
