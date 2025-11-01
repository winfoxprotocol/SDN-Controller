from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER
from ryu.controller.handler import set_ev_cls
from ryu.ofproto import ofproto_v1_3
from ryu.lib.packet import packet
from ryu.lib.packet import ethernet
from ryu.lib.packet import ether_types


class LearningSwitch(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(LearningSwitch, self).__init__(*args, **kwargs)
        # mac table structure: {switch_id: {mac: port_num}}
        self.mac_table = {}
        self.logger.info("Learning Switch initialized")

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        dp = ev.msg.datapath
        self.logger.info("Switch connected: %s", dp.id)
        
        # setup table miss
        self._configure_table_miss(dp)

    def _configure_table_miss(self,dp):
        """Configure what happens when no flow matches"""
        proto = dp.ofproto
        parse = dp.ofproto_parser

        # send unknown packets to controller
        match_all = parse.OFPMatch()
        ctrl_action = [parse.OFPActionOutput(proto.OFPP_CONTROLLER,
                                          proto.OFPCML_NO_BUFFER)]
        self._install_rule(dp, 0, match_all, ctrl_action)

    def _install_rule(self, dp, prio, match_spec, action_list, 
                      buf_id=None, idle_time=0, hard_time=0):
        """Install forwarding rule on switch"""
        proto = dp.ofproto
        parse = dp.ofproto_parser

        inst = [parse.OFPInstructionActions(proto.OFPIT_APPLY_ACTIONS,
                                             action_list)]
        
        if buf_id:
            mod = parse.OFPFlowMod(datapath=dp, buffer_id=buf_id,
                                    priority=prio, match=match_spec,
                                    instructions=inst, idle_timeout=idle_time,
                                    hard_timeout=hard_time)
        else:
            mod = parse.OFPFlowMod(datapath=dp, priority=prio,
                                    match=match_spec, instructions=inst,
                                    idle_timeout=idle_time,
                                    hard_timeout=hard_time)
        dp.send_msg(mod)

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        """Main packet processing logic"""
        mesg = ev.msg
        dp = mesg.datapath
        proto = dp.ofproto
        parse = dp.ofproto_parser
        port_in = mesg.match['in_port']

        pkt = packet.Packet(mesg.data)
        eth_header = pkt.get_protocols(ethernet.ethernet)[0]

        # ignore lldp
        if eth_header.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        dst_mac = eth_header.dst
        src_mac = eth_header.src
        switch_id = dp.id

        # init table for this switch if needed
        if switch_id not in self.mac_table:
            self.mac_table[switch_id] = {}

        self.logger.info("Packet in switch %s: src=%s dst=%s in_port=%s",
                         switch_id, src_mac, dst_mac, port_in)

        # learn source mac
        self._record_mac_location(switch_id,src_mac,port_in)

        # figure out where to send
        target_port = self._lookup_mac(switch_id, dst_mac,proto)
        
        # build action
        action_list = [parse.OFPActionOutput(target_port)]

        # install flow if we know destination
        if target_port != proto.OFPP_FLOOD:
            self._setup_forwarding_flow(dp, mesg, port_in, 
                                        dst_mac, src_mac, 
                                        action_list, proto)

        # send packet
        self._forward_packet(dp, mesg, port_in, action_list, proto)

    def _record_mac_location(self,sw_id, mac_addr, port_num):
        """Remember which port a MAC is on"""
        self.mac_table[sw_id][mac_addr] = port_num

    def _lookup_mac(self, sw_id, mac_addr,ofproto):
        """Find output port for destination MAC"""
        if mac_addr in self.mac_table[sw_id]:
            port = self.mac_table[sw_id][mac_addr]
            self.logger.info("Destination %s found on port %s", mac_addr, port)
            return port
        else:
            self.logger.info("Destination %s unknown, flooding", mac_addr)
            return ofproto.OFPP_FLOOD

    def _setup_forwarding_flow(self,dp,msg, in_p, dst, src, acts, proto):
        """Install flow entry to avoid future packet-ins"""
        parse = dp.ofproto_parser
        match_spec = parse.OFPMatch(in_port=in_p, eth_dst=dst, eth_src=src)
        
        # check if buffered
        if msg.buffer_id != proto.OFP_NO_BUFFER:
            self._install_rule(dp, 1, match_spec, acts, msg.buffer_id,
                          idle_time=10, hard_time=30)
            self.logger.info("Flow installed: switch=%s in_port=%s dst=%s -> out_port=%s",
                             dp.id, in_p, dst, acts[0].port)
        else:
            self._install_rule(dp, 1, match_spec, acts,
                          idle_time=10, hard_time=30)
            self.logger.info("Flow installed: switch=%s in_port=%s dst=%s -> out_port=%s",
                             dp.id, in_p, dst, acts[0].port)

    def _forward_packet(self, dp, msg, in_p, acts, proto):
        """Send the packet out"""
        parse = dp.ofproto_parser
        
        payload = None
        if msg.buffer_id == proto.OFP_NO_BUFFER:
            payload = msg.data

        pkt_out = parse.OFPPacketOut(datapath=dp, buffer_id=msg.buffer_id,
                                  in_port=in_p, actions=acts, data=payload)
        dp.send_msg(pkt_out)
