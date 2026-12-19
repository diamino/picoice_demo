'''
Pico-ICE DFU loader

by Diamino 2026
'''
import time
import icecram
import iceflash
import icefpga
from usb.device import get
import dfu

MAX_FIRMWARE_SIZE = 128 * 1024
NORMAL_BOOT_ENABLE = False
TRANS_TIMEOUT = 15
BOOT_WAIT = 15
WAIT_AFTER_LOAD = 1

TARGET_FLASH = 0
TARGET_CRAM = 1


def write_to_bytearray(bg, file_size: int) -> memoryview:
    ba = bytearray(file_size)
    offset = 0
    for b in bg:
        ba[offset:offset+len(b)] = b
        offset += len(b)
    return memoryview(ba)[:offset]


def read_from_bytearray(ba: bytearray, chunk_size: int):
    n_chunks = len(ba) // chunk_size
    remaining = len(ba) % chunk_size
    for chunk_no in range(n_chunks):
        offset = chunk_no * chunk_size
        yield ba[offset:offset + chunk_size]
    if remaining:
        yield ba[-remaining:]


def write_to_cram(bg) -> None:
    icecram.ice_cram_open()
    for b in bg:
        icecram.ice_cram_write(b)
    icecram.ice_cram_close()


def write_to_flash(bg) -> None:
    buffer = bytearray(iceflash.ICE_FLASH_PAGE_SIZE)
    bufptr = 0
    flash_offset = 0
    iceflash.ice_flash_open()
    for b in bg:
        # Calculate space left in buffer
        bufspace = len(buffer) - bufptr

        buffer[bufptr:min(bufptr+len(b), len(buffer))] = b[:bufspace]
        bufptr += len(b)
        if bufptr >= len(buffer):
            # Send buffer to flash
            iceflash.ice_flash_write(flash_offset, buffer)
            flash_offset += len(buffer)
        if len(b) > bufspace:
            buffer[0:len(b) - bufspace] = b[bufspace:]
            bufptr = len(b) - bufspace
        elif len(b) == bufspace:
            bufptr = 0
    if bufptr < len(buffer) and bufptr != 0:  # Some data left in buffer
        iceflash.ice_flash_write(flash_offset, buffer[:bufptr])
    icefpga.ice_fpga_start()
    del buffer


def wait_for_transmission(timeout: int = TRANS_TIMEOUT):
    fwstate = dfu.FirmwareState()

    dfu_device = dfu.DFUInterface(change_alt_cb=fwstate.alt_setting_changed, recv_block_cb=fwstate.block_received)

    usb = get()

    usb.init(
        dfu_device,
        builtin_driver=True,
        product_str="RP2040 MicroPython DFU"
    )

    start = time.time()
    while not dfu_device.firmware_complete and (time.time() < start + timeout):
        time.sleep(1)

    if not dfu_device.firmware_complete:
        print("Timeout...")
        return False

    print("Bitstream downloaded...")
    
    target = fwstate.alt_setting
    bitstream = fwstate.get_firmware

    if target == TARGET_FLASH:
        write_to_flash(read_from_bytearray(bitstream, iceflash.ICE_FLASH_PAGE_SIZE))
        print("Bitstream written to flash")
    elif target == TARGET_CRAM:
        write_to_cram(read_from_bytearray(bitstream, 128))
        print("Bitstream written to CRAM")
    time.sleep(WAIT_AFTER_LOAD)
    return True

def main():
    icefpga.ice_fpga_init(12)
    icefpga.ice_fpga_start()
    print("Ready to receive bitstream...")
    while True:
        wait_for_transmission(BOOT_WAIT)
        if NORMAL_BOOT_ENABLE:
            break

    print("Normal boot...")


if __name__ == '__main__':
    main()
