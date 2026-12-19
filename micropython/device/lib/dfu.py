import struct
import time
import binascii

from usb.device import get
from usb.device.core import Interface


# --------------------------------------------------
# Configuration
# --------------------------------------------------

MAX_FIRMWARE_SIZE = 128 * 1024
TRANSFER_SIZE = 1024

# Standard interface requests
USB_REQ_GET_INTERFACE = 10
USB_REQ_SET_INTERFACE = 11

# USB DFU requests
DFU_DNLOAD = 1
DFU_UPLOAD = 2
DFU_GETSTATUS = 3
DFU_CLRSTATUS = 4
DFU_GETSTATE = 5
DFU_ABORT = 6

# DFU status
STATUS_OK = 0x00
ERR_TARGET = 0x01
ERR_FILE = 0x02
ERR_ADDRESS = 0x08
ERR_NOTDONE = 0x09
ERR_STALLEDPKT = 0x0F

# DFU states
DFU_IDLE = 2
DFU_DNLOAD_SYNC = 3
DFU_DNBUSY = 4
DFU_DNLOAD_IDLE = 5
DFU_MANIFEST_SYNC = 6
DFU_MANIFEST = 7
DFU_ERROR = 10

# USB control callback stages
STAGE_SETUP = 1
STAGE_DATA = 2
STAGE_ACK = 3


# --------------------------------------------------
# DFU interface
# --------------------------------------------------

class DFUInterface(Interface):

    def __init__(self, change_alt_cb=None, recv_block_cb=None):
        super().__init__()

        # Firmware storage
        # self.firmware = bytearray(MAX_FIRMWARE_SIZE)
        self.firmware_length = 0
        self.firmware_complete = False

        # DFU state
        self.state = DFU_IDLE
        self.status = STATUS_OK

        self.active_alt = 0
        self.pending_alt = 0
        
        self.expected_block = 0
        self.pending_block = 0
        self.pending_length = 0
        self.pending_terminator = False

        # EP0 OUT transfer buffer
        self.download_buffer = bytearray(TRANSFER_SIZE)

        # Callbacks
        self.change_alt_cb = change_alt_cb
        self.recv_block_cb = recv_block_cb

    # ------------------------------------------------
    # USB descriptor
    # ------------------------------------------------

    def desc_cfg(self, desc, itf_num, ep_num, strs):

        # DFU mode interface:
        #
        # Class:    0xFE (Application Specific)
        # Subclass: 0x01 (DFU)
        # Protocol: 0x02 (DFU mode)
        # Endpoints: 0

        desc.interface(
            itf_num,
            0,
            bInterfaceClass=0xFE,
            bInterfaceSubClass=0x01,
            bInterfaceProtocol=0x02
        )

        # DFU Functional Descriptor
        #
        # bmAttributes:
        #   bit 0: Can download
        #   bit 1: Manifestation tolerant
        #
        # wDetachTimeOut: 0
        # wTransferSize: 1024
        # bcdDFUVersion: 1.1

        desc.extend(bytes([
            9, 0x21,
            0x03,
            0x00, 0x00,
            TRANSFER_SIZE & 0xFF,
            (TRANSFER_SIZE >> 8) & 0xFF,
            0x10, 0x01
        ]))

        # Second interface descriptor for alternate setting 1
        desc.extend(bytes([
            9, 0x04,
            itf_num,
            0x01,   # Alternate setting 1 
            0x00,   # No end points
            0xFE,   # Application specific
            0x01,   # DFU
            0x02,   # DFU mode
            0x00
        ]))

        desc.extend(bytes([
            9, 0x21,
            0x03,
            0x00, 0x00,
            TRANSFER_SIZE & 0xFF,
            (TRANSFER_SIZE >> 8) & 0xFF,
            0x10, 0x01
        ]))


    # ------------------------------------------------
    # State management
    # ------------------------------------------------

    def set_error(self, error):
        self.status = error
        self.state = DFU_ERROR

    def reset_download(self):
        self.firmware_length = 0
        self.firmware_complete = False

        self.expected_block = 0
        self.pending_length = 0
        self.pending_terminator = False

        self.state = DFU_IDLE
        self.status = STATUS_OK

    def on_reset(self):
        super().on_reset()

        # Preserve the received firmware in RAM across
        # USB bus resets, but clear any pending transfer.
        self.pending_length = 0
        self.pending_terminator = False

    # ------------------------------------------------
    # DFU GETSTATUS
    # ------------------------------------------------

    def get_status(self):
        return struct.pack(
            "<BBBBBB",
            self.status,  # bStatus
            0, 0, 0,      # bwPollTimeout (3 bytes)
            self.state,   # bState
            0             # iString
        )

    # ------------------------------------------------
    # Interface control transfers
    # ------------------------------------------------

    def on_interface_control_xfer(self, stage, request):

        bmRequestType = request[0]
        bRequest = request[1]

        wValue = request[2] | (request[3] << 8)
        wLength = request[6] | (request[7] << 8)

        # --------------------------------------------
        # SETUP stage
        # --------------------------------------------

        if stage == STAGE_SETUP:

            # Standard USB SET_INTERFACE
            if bmRequestType == 0x01 and bRequest == USB_REQ_SET_INTERFACE:

                if wLength != 0 or wValue not in (0, 1):
                    return False

                # # Do not switch while a block is pending.
                # for ctx in contexts:
                #     if ctx["pending_length"] or ctx["pending_terminator"]:
                #         return False

                self.pending_alt = wValue
                print(f"Request for alt {self.pending_alt}")
                return True

            # Standard USB GET_INTERFACE
            if bmRequestType == 0x81 and bRequest == USB_REQ_GET_INTERFACE:

                if wLength != 1 or wValue != 0:
                    return False

                return bytes([self.active_alt])

            # Only DFU class-specific interface requests from here (redundant)
            if bmRequestType not in (0x21, 0xA1):
                return False

            # DFU_DNLOAD: host -> device
            if bRequest == DFU_DNLOAD and bmRequestType == 0x21:

                if self.state not in (DFU_IDLE, DFU_DNLOAD_IDLE):
                    self.set_error(ERR_STALLEDPKT)
                    return False

                if wValue != self.expected_block:
                    self.set_error(ERR_STALLEDPKT)
                    return False

                if wLength > TRANSFER_SIZE:
                    self.set_error(ERR_STALLEDPKT)
                    return False

                if wLength == 0:

                    if self.firmware_length == 0:
                        self.set_error(ERR_NOTDONE)
                        return False

                    self.pending_terminator = True
                    return True

                if self.firmware_length + wLength > MAX_FIRMWARE_SIZE:
                    self.set_error(ERR_ADDRESS)
                    return False

                self.pending_block = wValue
                self.pending_length = wLength

                # Return a writable buffer for EP0 OUT.
                return memoryview(self.download_buffer)[:wLength]

            # DFU_GETSTATUS
            if bRequest == DFU_GETSTATUS and bmRequestType == 0xA1:

                if wLength != 6:
                    return False

                return self.get_status()

            # DFU_GETSTATE
            if bRequest == DFU_GETSTATE and bmRequestType == 0xA1:

                if wLength != 1:
                    return False

                return bytes([self.state])

            # DFU_CLRSTATUS
            if bRequest == DFU_CLRSTATUS and bmRequestType == 0x21:

                if wLength != 0 or self.state != DFU_ERROR:
                    return False

                self.status = STATUS_OK
                self.state = DFU_IDLE
                self.expected_block = 0
                return True

            # DFU_ABORT
            if bRequest == DFU_ABORT and bmRequestType == 0x21:

                if wLength != 0:
                    return False

                if self.state not in (DFU_IDLE, DFU_DNLOAD_IDLE):
                    return False

                self.reset_download()
                return True

            # DFU_UPLOAD is deliberately unsupported.
            return False

        # --------------------------------------------
        # DATA stage
        # --------------------------------------------

        if stage == STAGE_DATA:
            return True

        # --------------------------------------------
        # ACK stage
        # --------------------------------------------

        if stage == STAGE_ACK:

            # Complete SET_INTERFACE.
            if bmRequestType == 0x01 and bRequest == USB_REQ_SET_INTERFACE:
                self.active_alt = self.pending_alt
                if self.change_alt_cb:
                    self.change_alt_cb(self.active_alt)
                print(f"Pending alt {self.pending_alt} is now active")
                return True
            
            if bmRequestType == 0x21 and bRequest == DFU_DNLOAD:

                # Commit a received firmware block only
                # after successful completion of EP0.
                if self.pending_length:

                    length = self.pending_length
                    offset = self.firmware_length

                    # self.firmware[
                    #     offset:offset + length
                    # ] = self.download_buffer[:length]

                    self.firmware_length += length
                    self.expected_block += 1

                    self.pending_length = 0
                    if self.recv_block_cb:
                        self.recv_block_cb(self.download_buffer[:length])
                    self.state = DFU_DNLOAD_SYNC

                # Zero-length DNLOAD ends the image.
                elif self.pending_terminator:

                    self.pending_terminator = False
                    self.state = DFU_MANIFEST_SYNC

            elif bmRequestType == 0xA1 and bRequest == DFU_GETSTATUS:

                if self.state == DFU_DNLOAD_SYNC:
                    self.state = DFU_DNLOAD_IDLE

                elif self.state == DFU_MANIFEST_SYNC:
                    self.state = DFU_MANIFEST

                elif self.state == DFU_MANIFEST:
                    self.state = DFU_IDLE
                    self.firmware_complete = True

            return True

        return False


# --------------------------------------------------
# Callbacks
# --------------------------------------------------
class FirmwareState():

    alt_setting = 0
    firmware_buffer = bytearray(MAX_FIRMWARE_SIZE)
    firmware_length = 0

    def alt_setting_changed(self, alt_set):
        self.alt_setting = alt_set
        print(f"Alternate setting changed to {alt_set}")

    def block_received(self, block):
        length = len(block)
        self.firmware_buffer[self.firmware_length:self.firmware_length+length] = block
        self.firmware_length += length

    @property
    def get_firmware(self):
        return memoryview(self.firmware_buffer)[:self.firmware_length]


# --------------------------------------------------
# Start USB device
# --------------------------------------------------

if __name__ == "__main__":
    fwstate = FirmwareState()

    dfu = DFUInterface(change_alt_cb=fwstate.alt_setting_changed, recv_block_cb=fwstate.block_received)

    usb = get()

    usb.init(
        dfu,
        builtin_driver=True,
        product_str="RP2040 MicroPython DFU"
    )

    print("DFU interface initialized")
    print("Maximum image size:", MAX_FIRMWARE_SIZE)
    print("Transfer size:", TRANSFER_SIZE)

    while not dfu.firmware_complete:
        time.sleep(1)

    if dfu.firmware_complete:
        print("Firmware received")
        print("Length:", fwstate.firmware_length)


        print("First 16 bytes:", binascii.hexlify(fwstate.firmware_buffer[:16]))
