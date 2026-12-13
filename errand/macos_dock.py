"""Set the badge on Errand's own Dock tile from the GTK main thread."""
import ctypes as C


class MacDockBadge:
    def __init__(self):
        self.appkit = C.CDLL('/System/Library/Frameworks/AppKit.framework/AppKit')
        self.objc = C.CDLL('/usr/lib/libobjc.A.dylib')
        self.objc.objc_getClass.argtypes = [C.c_char_p]
        self.objc.objc_getClass.restype = C.c_void_p
        self.objc.sel_registerName.argtypes = [C.c_char_p]
        self.objc.sel_registerName.restype = C.c_void_p
        pointer = C.c_void_p
        lookup = self.objc.sel_registerName
        send = C.CFUNCTYPE(pointer, pointer, pointer)(('objc_msgSend', self.objc))
        self.make_string = C.CFUNCTYPE(pointer, pointer, pointer, C.c_char_p)(
            ('objc_msgSend', self.objc))
        self.set_label = C.CFUNCTYPE(None, pointer, pointer, pointer)(('objc_msgSend', self.objc))
        self.release = C.CFUNCTYPE(None, pointer, pointer)(('objc_msgSend', self.objc))
        application = send(self.objc.objc_getClass(b'NSApplication'), lookup(b'sharedApplication'))
        self.tile = send(application, lookup(b'dockTile'))
        if not self.tile:
            raise RuntimeError('Dockのバッジを設定できません。')
        self.string_class = self.objc.objc_getClass(b'NSString')
        self.allocate = send
        self.alloc_selector = lookup(b'alloc')
        self.init_selector = lookup(b'initWithUTF8String:')
        self.label_selector = lookup(b'setBadgeLabel:')
        self.release_selector = lookup(b'release')

    def set_count(self, count):
        label = None
        if count:
            instance = self.allocate(self.string_class, self.alloc_selector)
            label = self.make_string(instance, self.init_selector, str(count).encode('ascii'))
        try:
            self.set_label(self.tile, self.label_selector, label)
        finally:
            if label:
                self.release(label, self.release_selector)
