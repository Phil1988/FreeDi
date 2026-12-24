# Copyright (C) 2024-2026 Phil1988 (C0co)
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# FreeDi Module for Klipper
# This module registers a custom [FreeDi] section in the printer.cfg file
# and loads the associated parameters.

import logging

class FreeDi:
    def __init__(self, config):
        # Read parameters from the configuration file
        self.printer_model = config.get('printer_model', 'unknown')
        self.baudrate = config.get('baudrate', 115200)
        self.serial_port = config.get('serial_port', '/dev/ttyS1')
        self.url = config.get('url', '127.0.0.1')
        self.moonraker_port = config.get('moonraker_port', '7125')
        self.webUI_port = config.get('webUI_port', '80')
        self.api_key = config.get('api_key', 'XXXXXX')
        self.klippy_socket = config.get('klippy_socket', '/home/mks/printer_data/comms/klippy.sock')
        self.channel = config.get('channel', 'stable')
        self.wizard = config.get('wizard', 'True')
        self.preset1_name = config.get('preset1_name', 'PLA')
        self.preset2_name = config.get('preset2_name', 'ASA')
        self.preset3_name = config.get('preset3_name', 'PETG')
        self.preset4_name = config.get('preset4_name', 'TPU')
        self.default_temp_extruder = config.get('default_temp_extruder', '220')
        self.default_temp_bed = config.get('default_temp_bed', '60')
        self.default_temp_chamber = config.get('default_temp_chamber', '45')
        self.default_speed_partfan = config.get('default_speed_partfan', '100')
        self.default_speed_sidefan = config.get('default_speed_sidefan', '100')
        self.default_speed_filterfan = config.get('default_speed_filterfan', '100')
        self.sync_case_light_with_display = config.get('sync_case_light_with_display', 'True')
        self.default_brightness = config.get('default_brightness', '100')
        self.lcd_dim_time = config.get('lcd_dim_time', '10')    
        self.lcd_dim_brightness = config.get('lcd_dim_brightness', '15')
        self.lcd_sleep_time = config.get('lcd_sleep_time', '20')
        self.install_klipper_module = config.get('install_klipper_module', 'False')
        self.flash_MCU = config.get('flash_MCU', 'False')
        self.flash_toolhead = config.get('flash_toolhead', 'False')
        self.flash_display = config.get('flash_display', 'False')

        # Default extrusion lengths for the Extruder menu (in millimeters)
        self.extruder_length_1 = config.get('extruder_length_1', '10.0')
        self.extruder_length_2 = config.get('extruder_length_2', '20.0')
        self.extruder_length_3 = config.get('extruder_length_3', '50.0')
        
        # Default move and extrude step lengths for Move and Move&Extrude menus (in millimeters)
        self.move_extrude_length_1 = config.get('move_extrude_length_1', '0.1')
        self.move_extrude_length_2 = config.get('move_extrude_length_2', '1.0')
        self.move_extrude_length_3 = config.get('move_extrude_length_3', '10.0')
        self.move_extrude_length_4 = config.get('move_extrude_length_4', '50.0')
        self.move_extrude_length_5 = config.get('move_extrude_length_5', '100.0')
        
        # Enable visual feedback on touch events
        self.touch_acoustic_feedback = config.get('touch_acoustic_feedback', 'True')

        # FreeDi v3: display language and emergency-stop confirmation (the menus write them)
        self.language = config.get('language', 'en')
        self.estop_confirm = config.get('estop_confirm', 'False')
        # Every other option of [freedi] belongs to FreeDi, not to Klipper: read it, so a
        # setting a later FreeDi adds never stops Klipper ("Option ... is not valid").
        for option in config.get_prefix_options(''):
            config.get(option)


        # Log the loaded parameters (for debugging purposes)
        self.log_info(f"FreeDi loaded: printer_model={self.printer_model}, "
                      f"baudrate={self.baudrate}, serial_port={self.serial_port}")

    def log_info(self, message):
        # Use Klipper's integrated logging system to output messages
        logging.info(message)


# Klipper initialization function
# This function is called when the [FreeDi] section is found in the printer.cfg
def guard_clock_sync():
    # If the "get_uptime" request is retransmitted while Klipper connects to an MCU, the answer
    # has no send time (0). Klipper uses it anyway, estimates a wrong MCU clock and stops with
    # "Timer too close". Ask again for an answer with a time. After 5 tries, on any error and on
    # a Klipper that looks different everything is as without this function.
    try:
        import clocksync
        original = clocksync.ClockSync.connect
        if getattr(original, 'freedi_guard', False):
            return  # Klipper restarts in the same process

        def connect(self, serial):
            try:
                send = serial.send_with_response
                pause, monotonic = self.reactor.pause, self.reactor.monotonic

                def send_with_time(msg, response, *args, **kwargs):
                    first = params = send(msg, response, *args, **kwargs)
                    try:
                        tries = 0
                        while (msg == 'get_uptime' and params['#sent_time'] == 0
                               and tries < 5):
                            tries += 1
                            pause(monotonic() + 0.050)
                            params = send(msg, response, *args, **kwargs)
                        if tries:
                            logging.info("FreeDi: get_uptime was retransmitted, asked again"
                                         " %d times, send time %.3f",
                                         tries, params['#sent_time'])
                        return params if params['#sent_time'] else first
                    except Exception:
                        logging.exception("FreeDi: asking for get_uptime again failed")
                        return first

                serial.send_with_response = send_with_time
            except Exception:
                logging.exception("FreeDi: clock sync guard not active")
                return original(self, serial)
            try:
                return original(self, serial)
            finally:
                del serial.send_with_response  # the method of the class again

        connect.freedi_guard = True
        clocksync.ClockSync.connect = connect
    except Exception:
        logging.exception("FreeDi: clock sync guard not installed")


def load_config(config):
    guard_clock_sync()
    return FreeDi(config)

