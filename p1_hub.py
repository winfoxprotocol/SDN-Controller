from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, MAIN_DISPATCHER
from ryu.controller.handler import set_ev_cls
from ryu.ofproto import ofproto_v1_3
from ryu.lib.packet import packet
from ryu.lib.packet import ethernet
from ryu.lib.packet import ether_types


class HubController(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super(HubController, self).__init__(*args, **kwargs)
        self.logger.info("Hub Controller initialized")

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features_handler(self, ev):
        dp = ev.msg.datapath
        self.logger.info("Switch connected: %s", dp.id)
        
        # setup initial flow
        self._setup_miss_flow(dp)

    def _setup_miss_flow(self,datapath):
        """Install the table-miss entry"""
        proto = datapath.ofproto
        parse = datapath.ofproto_parser
        
        empty_match = parse.OFPMatch()
        send_to_ctrl = [parse.OFPActionOutput(proto.OFPP_CONTROLLER,
                                          proto.OFPCML_NO_BUFFER)]
        self._push_flow(datapath, 0, empty_match, send_to_ctrl)

    def _push_flow(self, dp, prio, match_rule, action_list, buf_id=None):
        """Push flow rule to switch"""
        proto = dp.ofproto
        parse = dp.ofproto_parser

        instructions = [parse.OFPInstructionActions(proto.OFPIT_APPLY_ACTIONS,
                                             action_list)]
        
        if buf_id:
            flow_mod = parse.OFPFlowMod(datapath=dp, buffer_id=buf_id,
                                    priority=prio, match=match_rule,
                                    instructions=instructions)
        else:
            flow_mod = parse.OFPFlowMod(datapath=dp, priority=prio,
                                    match=match_rule, instructions=instructions)
        
        dp.send_msg(flow_mod)

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in_handler(self, ev):
        """Process incoming packets"""
        mesg = ev.msg
        dp = mesg.datapath
        proto = dp.ofproto
        parse = dp.ofproto_parser
        port_in = mesg.match['in_port']

        pkt = packet.Packet(mesg.data)
        eth_pkt = pkt.get_protocols(ethernet.ethernet)[0]

        # skip lldp
        if eth_pkt.ethertype == ether_types.ETH_TYPE_LLDP:
            return

        src_addr = eth_pkt.src
        dst_addr = eth_pkt.dst
        switch_id = dp.id

        self.logger.info("Packet in switch %s: src=%s dst=%s in_port=%s",
                         switch_id, src_addr, dst_addr, port_in)

        # broadcast behavior
        self._broadcast_packet(mesg, dp, proto, parse, port_in)

    def _broadcast_packet(self,msg, datapath, ofproto, parser, in_port):
        """Send packet to all ports"""
        flood_action = [parser.OFPActionOutput(ofproto.OFPP_FLOOD)]

        payload = None
        if msg.buffer_id == ofproto.OFP_NO_BUFFER:
            payload = msg.data

        pkt_out = parser.OFPPacketOut(datapath=datapath, buffer_id=msg.buffer_id,
                                  in_port=in_port, actions=flood_action, data=payload)
        datapath.send_msg(pkt_out)
